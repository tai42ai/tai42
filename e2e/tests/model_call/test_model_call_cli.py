"""``tai model call``: the real console script against the model-call stack.

Over ``model_call_stack`` as a person: an ``--attach`` with no text uploads the file and the model reads it as an
image; a run that pauses prints its ``pause`` and exits zero; a command interrupted inside a tool call ends the run,
its row ``aborted`` and no model request after it, with ``--stream`` and without.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e.channel_stubs import TINY_PNG
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_setup import person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import cli_json, run_tai, running_tai
from tai42_e2e.waiting import wait_for_async

from ._model_call_pause_support import paused_on, pending_with
from ._model_call_support import image_urls, new_ended_row, seen_runs, sent_messages

pytestmark = pytest.mark.needs("helper:llm", "probe-tools", "cli", "setting:checkpoint:redis")


async def test_an_attachment_with_no_text_is_read_by_the_model(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    key = person_key(model_call_stack, uniq)
    photo = tmp_path / "photo.png"
    photo.write_bytes(TINY_PNG)
    answer = uniq("seen")
    llm_stub.reset()
    llm_stub.script([{"content": answer}])

    result = await asyncio.to_thread(
        run_tai, model_call_stack.base_url(), key.token, tmp_path, "model", "call", "--attach", str(photo)
    )

    assert cli_json(result)["answer"] == answer
    (user,) = [message for message in sent_messages(llm_stub) if message["role"] == "user"]
    assert [url.split(",")[0] for url in image_urls(user)] == ["data:image/png;base64"]


async def test_a_run_that_pauses_prints_its_pause_and_exits_zero(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    key = person_key(model_call_stack, uniq)
    question = uniq("pause here")
    llm_stub.reset()
    llm_stub.script(
        [
            {
                "tool_call": {
                    "name": "e2e_model_call_async_ask",
                    "arguments": {"question": question, "expiry_seconds": 3600},
                }
            }
        ]
    )

    result = await asyncio.to_thread(
        run_tai,
        model_call_stack.base_url(),
        key.token,
        tmp_path,
        "model",
        "call",
        uniq("ask"),
        "--tool",
        "e2e_model_call_async_ask",
    )

    pending = await pending_with(key.api(model_call_stack.base_url()), question)
    assert paused_on(cli_json(result)) == pending["interaction_id"]


@pytest.mark.parametrize("stream", [True, False], ids=["stream", "json"])
async def test_an_interrupted_command_ends_the_run_inside_its_tool_call(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], tmp_path: Path, stream: bool
) -> None:
    key = person_key(model_call_stack, uniq)
    api = key.api(model_call_stack.base_url())
    seen = await seen_runs(api)
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": "e2e_sleep", "arguments": {"seconds": 5}}}, {"content": "never asked"}])
    args = ["model", "call", uniq("sleep"), "--tool", "e2e_sleep", *(["--stream"] if stream else [])]

    async def asked() -> bool | None:
        return True if llm_stub.requests else None

    with running_tai(model_call_stack.base_url(), key.token, tmp_path, *args) as running:
        if stream:
            await asyncio.to_thread(running.wait_printed, "tool.call")
        else:
            await wait_for_async(asked, deadline=SESSION_DEADLINE, message="the model was never asked")
        running.interrupt()
        await asyncio.to_thread(running.ended)

    row = await new_ended_row(api, seen, "api:model-call")
    assert row["outcome"] == "aborted", row
    await asyncio.sleep(6)  # noqa: TID251 — past the tool's own sleep, where a run left going would ask again
    assert len(llm_stub.requests) == 1
