"""A session in the CLI's lists: its turn's pending ask in ``tai interactions list``, and the turn's run, with the
connection it was handed, in ``tai runs list``."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e.connections import start_connect
from tai42_e2e.pending_asks import find_pending
from tai42_e2e.session_log import event
from tai42_e2e.session_rows import turn_row
from tai42_e2e.session_setup import close, opened, person_key, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import cli_text, run_tai, table_rows
from tai42_e2e_kinds.names import SIGNIN_CONNECTOR, SIGNIN_KIND

pytestmark = pytest.mark.needs(
    "kind:versioning", "setting:agent-kind:e2e-fake-kind", "setting:agent-kind:e2e-signin-kind", "cli"
)


async def test_a_turn_s_ask_and_its_run_are_rows_of_the_printed_lists(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    key = person_key(sessions_stack, uniq)
    api = key.api(sessions_stack.base_url())
    await start_connect(api, SIGNIN_CONNECTOR, way="form", fields={"token": "e2e-sign-in-token"})
    form = {"type": "object", "properties": {"name": {"type": "string"}}}
    ask = {"question": uniq("pick-one"), "answer_format": "form", "schema": form}
    session_id = await opened(api, await template(api, uniq, kind=SIGNIN_KIND, kind_settings={"ask": ask}))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "go"})
    ask_id = (await event(api, session_id, "ask"))["data"]["ask_id"]

    def listed(*args: str) -> list[dict[str, str]]:
        return table_rows(cli_text(run_tai(sessions_stack.origin(), key.token, tmp_path, *args, json_flag=False)))

    item = await find_pending(sessions_stack, sessions_stack.port_a, key.token, ask["question"])
    (asked,) = listed("interactions", "list")
    assert list(asked) == [
        "interaction_id",
        "question",
        "answer_format",
        "format_payload",
        "payload",
        "created_at",
        "timeout_at",
    ]
    assert (asked["interaction_id"], asked["question"], asked["answer_format"]) == (ask_id, ask["question"], "form")
    assert json.loads(asked["format_payload"]) == item["format_payload"]
    assert asked["payload"] == ""

    await api.post(f"/api/interactions/{ask_id}/answer", json={"answer": {"name": "one"}})
    run = await turn_row(api, session_id, 1, ended=True)
    (printed,) = listed("runs", "list", "--session", session_id)
    assert list(printed) == [
        "runId",
        "kind",
        "door",
        "principal",
        "key",
        "tool",
        "preset",
        "version",
        "session",
        "turn",
        "outcome",
        "startedAt",
        "endedAt",
        "costUsd",
        "inputTokens",
        "outputTokens",
        "attempts",
        "connections",
    ]
    assert (printed["runId"], printed["session"], printed["turn"]) == (run["runId"], session_id, "1")
    assert (printed["principal"], printed["outcome"]) == (key.owner_id, run["outcome"])
    assert printed["connections"] == "1"
    await close(api, session_id)
