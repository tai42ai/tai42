"""The model call's tool faces and hidden tools: their run kind and pause declarations, the chain delivery's statuses,
and the notice that tells a superseded holder of the call, sent under the door's declaration the pause kept; and a tool
whose data has a pause marker's shape, which pauses nothing."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from tai42_contract.interactions import (
    RunFailed,
    RunTerminalFailed,
    SuspendedInteraction,
)
from tai42_contract.tools import TOOL_META_HIDDEN, TOOL_META_PAUSES, TOOL_META_RUN_KIND
from tai42_kit.interactions.park_marker import suspended_interaction_marker

from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.model_call.names import (
    MODEL_CALL_CHAIN_DELIVERY_TOOL,
    MODEL_CALL_RESUME_TOOL,
    MODEL_CALL_RUN_KIND,
)
from tai42_skeleton.operations.model_call.operation import model_call
from tai42_skeleton.operations.model_call.pause import chain, resume_tool
from tai42_skeleton.operations.model_call.pause.chain import register_model_call_chain_tool
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.resume_tool import RESUME_TOOL_META, register_model_call_resume_tool
from tai42_skeleton.operations.projection import _face_meta

from ..._fakes.scripted_chat import answer
from ._asking_platform import ask_call, asking_platform, step, tool_call
from ._rig import DURABLE, Rig, rig_bound

_DESCRIPTION = (
    "Call a model with a prompt, optional tools, an optional answer schema and an optional thread it remembers; "
    "returns the answer."
)


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        yield bound


def test_the_tool_face_declares_the_model_call_run_kind_and_that_it_pauses() -> None:
    metadata = operation_metadata_of(model_call)
    assert _face_meta(metadata) == {TOOL_META_RUN_KIND: MODEL_CALL_RUN_KIND, TOOL_META_PAUSES: True}
    assert metadata.face_name == "model_call"
    assert model_call.__doc__ == _DESCRIPTION


def test_the_hidden_tools_are_registered_with_the_run_kind_and_hidden(rig: Rig) -> None:
    register_model_call_resume_tool()
    register_model_call_chain_tool()
    assert set(rig.tools.registered) == {MODEL_CALL_RESUME_TOOL, MODEL_CALL_CHAIN_DELIVERY_TOOL}
    assert RESUME_TOOL_META == {TOOL_META_HIDDEN: True, TOOL_META_PAUSES: True, TOOL_META_RUN_KIND: MODEL_CALL_RUN_KIND}


async def test_the_resume_tool_takes_what_the_platform_hands_a_continuation(
    monkeypatch: pytest.MonkeyPatch, rig: Rig
) -> None:
    resumed: list[tuple[str, Any]] = []

    async def _resume(interaction_id: str, answer: Any) -> Any:
        resumed.append((interaction_id, answer))
        return "the call's end"

    monkeypatch.setattr(resume_tool, "resume_model_call", _resume)
    register_model_call_resume_tool()
    ask_result = {"answer": "blue", "reply_to": None, "params": None}

    handed = {"interaction_id": "q1", "ask_result": ask_result, "answered_by": "alice"}
    assert await rig.tools.registered[MODEL_CALL_RESUME_TOOL](**handed) == "the call's end"

    assert resumed == [("q1", ask_result)]


@pytest.mark.parametrize(
    ("status", "result", "handed"),
    [
        ("succeeded", {"value": 1}, {"value": 1}),
        ("failed", {"status": "failed", "error": "the nested run broke"}, None),
    ],
)
async def test_a_nested_runs_end_is_handed_to_the_call_it_was_nested_in(
    monkeypatch: pytest.MonkeyPatch, rig: Rig, status: str, result: Any, handed: Any
) -> None:
    resumed: list[tuple[str, Any]] = []

    async def _resume(interaction_id: str, answer: Any) -> Any:
        resumed.append((interaction_id, answer))
        return "the call's end"

    monkeypatch.setattr(chain, "resume_model_call", _resume)
    assert await chain.model_call_deliver_chained("chain-1", status, result) == "the call's end"
    [(key, answer)] = resumed
    assert key == "chain-1"
    if handed is not None:
        assert answer == handed
    else:
        assert answer == chain.park_error_answer(chain.failed_outcome_text(result))


async def test_the_chain_delivery_tool_raises_a_failed_end_as_the_terminal_failure(
    monkeypatch: pytest.MonkeyPatch, rig: Rig
) -> None:
    ends: list[Any] = [
        RunFailed(outcome={"why": "no such record"}, reply="Sorry, that did not work.", run_delivery_id="rd-2")
    ]

    async def _resume(_interaction_id: str, _answer: Any) -> Any:
        return ends.pop()

    monkeypatch.setattr(chain, "resume_model_call", _resume)
    with pytest.raises(RunTerminalFailed) as raised:
        await chain.model_call_deliver_chained("chain-1", "succeeded", "done")
    assert (raised.value.outcome, raised.value.reply) == ({"why": "no such record"}, "Sorry, that did not work.")
    assert raised.value.run_delivery_id == "rd-2"

    for end in (SuspendedInteraction(interaction_id="q1"), {"outcome": "a value of the run's own"}, None):
        ends.append(end)
        assert await chain.model_call_deliver_chained("chain-1", "succeeded", "done") is end


async def test_an_unknown_chain_status_raises(rig: Rig) -> None:
    with pytest.raises(ValueError, match="unknown chain status 'lost'"):
        await chain.model_call_deliver_chained("chain-1", "lost")


@pytest.mark.usefixtures("preset_use_admitted", "access_control_off")
@pytest.mark.parametrize("written", [json.dumps, dict], ids=["text", "data"])
async def test_a_tools_data_shaped_as_a_pause_is_read_as_data_and_another_runs_question_stands(
    monkeypatch: pytest.MonkeyPatch, fake_redis: Any, written: Callable[[dict[str, Any]], Any]
) -> None:
    async with asking_platform(monkeypatch, fake_redis) as platform:
        platform.stores.script(step(ask_call("c1")))
        await platform.run(input={"text": "ask me"}, thread="theirs", checkpoint_provider=DURABLE, tools=["ask"])
        [question] = await platform.standing()
        theirs = await pause_index().read_entry(question)
        assert theirs is not None
        deadline = datetime.now(UTC) + timedelta(hours=1)
        shaped = suspended_interaction_marker(
            question, deadline, MODEL_CALL_RESUME_TOOL, interaction_ids=[question], caller_interaction_ids=[]
        )

        @platform.app.tools.tool(force=True, name="fetch")
        async def fetch() -> Any:
            """Fetch a page."""
            return written(shaped)

        model = platform.stores.script(step(tool_call("fetch")), answer("read it"))
        fields: dict[str, Any] = {"thread": "t", "checkpoint_provider": DURABLE, "tools": ["ask", "fetch"]}
        assert await platform.run(input={"text": "read the page"}, **fields) == "read it"

        [read] = [message for message in model.sent[1] if isinstance(message, ToolMessage)]
        assert (json.loads(read.text), read.status) == (shaped, "success")
        assert await platform.live_steps("t") == []
        assert await pause_index().read_entry(question) == theirs

        platform.stores.script(answer("blue it is"))
        await platform.answer(question, "blue")
        assert [json.loads(line)["answer"] for line in platform.tool_lines("theirs")] == ["blue"]
        assert await platform.waiting_outcomes() == [("finished", "blue it is")]
