"""The turns a ``claude_code`` engine opens of its own, on the holder's side, its engine and Claude Code real and its
model scripted: one a background task's end begins, opened with no kind and named at its end by the kind Claude Code
gives it, two opened in order, one whose credential no longer resolves refused with the refusal's text, a task ending
while a platform turn runs, and one going on across a take-over."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_driving import (
    SESSION_DEADLINE,
    TAKE_OVER_DEADLINE,
    close,
    event,
    events_named,
    state,
)
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for

from ._claude_support import (
    BASH_ALLOWED,
    DONE,
    TAKE_OVER_CASE_TIMEOUT,
    ask_kept,
    claude_session,
    kind_events,
    lose_the_holder_for_good,
    model_held,
    sent_turn,
    session_workspace,
    signed_in,
    tool_call,
    turn_ended,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

#: What Claude Code names as the beginning of a turn a background task's end begins.
_TASK_ENDED = "task-notification"


def _background(seconds: int) -> dict[str, Any]:
    """The model's reply that runs a background command that ends after ``seconds``."""
    return tool_call("Bash", command=f"sleep {seconds}", run_in_background=True, description="Wait")


async def _started(api: ApiClient, session_id: str, turn: int) -> dict[str, Any]:
    (started,) = [frame for frame in await events_named(api, session_id, "turn.started") if frame["turn"] == turn]
    return started


async def _waiting_in_the_background(
    stack: TaiStack, uniq: Callable[[str], str], text: str = "wait in the background"
) -> tuple[ApiClient, str, int]:
    """A person's session that ran a turn of ``text`` to its end, its engine kept running; the person's client, the
    session's id and the turn's number."""
    api = await signed_in(stack, uniq)
    session_id = await claude_session(api, uniq, keep_running=True, kind_settings=BASH_ALLOWED)
    number = await sent_turn(api, session_id, text)
    await turn_ended(api, session_id, number)
    return api, session_id, number


async def test_a_background_task_s_end_opens_a_turn_of_the_engine_s_own_under_the_kind_claude_code_names(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([_background(1), DONE, {"content": "noted", "usage": {"input_tokens": 4, "output_tokens": 2}}])
    api, session_id, number = await _waiting_in_the_background(claude_agent_stack, uniq)

    own = number + 1
    ended = await turn_ended(api, session_id, own)
    started = await _started(api, session_id, own)
    # Claude Code names the turn's beginning with its first message, read after the open.
    assert started["data"]["origin"] == {"source": "engine", "kind": None}
    assert started["frame_id"]
    assert ended["data"]["origin"] == {"source": "engine", "kind": _TASK_ENDED}
    final, (name, usage) = await kind_events(api, session_id, own)
    assert final == ("message.final", {"text": "noted", "structured": None})
    assert (name, usage["input_tokens"], usage["output_tokens"]) == ("usage", 4, 2)
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_two_turns_of_the_engine_s_own_open_in_order(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    both = {"tool_calls": [_background(1)["tool_call"], _background(4)["tool_call"]]}
    llm_stub.script([both, DONE, {"content": "first"}, {"content": "second"}])
    api, session_id, number = await _waiting_in_the_background(claude_agent_stack, uniq)

    await turn_ended(api, session_id, number + 2)
    finals = [(frame["turn"], frame["data"]["text"]) for frame in await events_named(api, session_id, "message.final")]
    assert finals[-2:] == [(number + 1, "first"), (number + 2, "second")]
    own_ends = (await events_named(api, session_id, "turn.ended"))[1:]
    assert [frame["data"]["origin"]["kind"] for frame in own_ends] == [
        _TASK_ENDED,
        _TASK_ENDED,
    ]
    await close(api, session_id)


async def test_an_engine_s_turn_whose_credential_no_longer_resolves_is_refused_with_its_text(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([_background(8), DONE, DONE])
    api, session_id, _ = await _waiting_in_the_background(claude_agent_stack, uniq)
    (connection,) = (await api.get("/api/connections"))["items"]
    await api.delete(f"/api/connections/{connection['connection_id']}")

    refused = await event(api, session_id, "error")
    assert refused["turn"] == 0
    assert refused["data"]["code"] == "credential_unresolved"
    assert len(await events_named(api, session_id, "turn.started")) == 1
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_task_that_ends_while_a_platform_turn_runs_reaches_the_model_and_every_turn_ends_once(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    marked = tool_call("Bash", command="sleep 8; touch task-ended", run_in_background=True, description="Wait")
    llm_stub.script([marked, DONE, DONE, DONE, DONE])
    api, session_id, number = await _waiting_in_the_background(claude_agent_stack, uniq)
    # The next platform turn's model is held past the task's end.
    llm_stub.hold()
    second = await sent_turn(api, session_id, "next")
    await model_held(llm_stub)
    mark = session_workspace(claude_agent_stack, session_id) / "task-ended"
    wait_for(lambda: mark.exists() or None, deadline=SESSION_DEADLINE, message="the background task never ended")
    llm_stub.release()

    await turn_ended(api, session_id, second)
    await state(api, session_id, "idle")
    started = [frame["turn"] for frame in await events_named(api, session_id, "turn.started")]
    ended = [frame["turn"] for frame in await events_named(api, session_id, "turn.ended")]
    assert started == ended
    assert started[:2] == [number, second]
    assert any(_TASK_ENDED in json.dumps(request["messages"][-1]) for request in llm_stub.message_turns[2:])
    assert "engine_turn_refused" not in [
        frame["data"]["code"] for frame in await events_named(api, session_id, "error")
    ]
    await close(api, session_id)


@pytest.mark.timeout(TAKE_OVER_CASE_TIMEOUT)
@pytest.mark.needs("topology:replicas", "process:restart", "mutable")
async def test_an_engine_s_turn_running_at_a_take_over_goes_on_under_the_next_holder_and_ends_once(
    takeover_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    region = {
        "question": "Go on?",
        "header": "Go on",
        "options": [{"label": "yes", "description": "Go on"}, {"label": "no", "description": "Stop"}],
        "multiSelect": False,
    }
    llm_stub.script([_background(1), DONE, tool_call("AskUserQuestion", questions=[region]), DONE])
    api, session_id, number = await _waiting_in_the_background(takeover_stack, uniq)
    raised = await event(api, session_id, "ask")
    own = raised["turn"]
    assert own == number + 1
    ask_id = raised["data"]["ask_id"]
    await ask_kept(api, ask_id)
    api = lose_the_holder_for_good(takeover_stack, api)
    await api.post(f"/api/interactions/{ask_id}/answer", json={"answer": {"q1": "yes"}})

    ended = await turn_ended(api, session_id, own, deadline=TAKE_OVER_DEADLINE)
    assert ended["data"]["stopped"] is False
    assert [frame["turn"] for frame in await events_named(api, session_id, "turn.started")] == [number, own]
    assert [frame["turn"] for frame in await events_named(api, session_id, "turn.ended")] == [number, own]
    await close(api, session_id)
