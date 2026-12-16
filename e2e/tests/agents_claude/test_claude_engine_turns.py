"""The turns a ``claude_code`` engine opens of its own, on the holder's side, its engine and Claude Code real and its
model scripted: one a background task's end begins, opened with no kind and named at its end by the kind Claude Code
gives it, two opened in order, one whose credential no longer resolves refused with the refusal's text, a task ending
while a platform turn runs, and one running at a take-over lost with the fake sandbox's compute, which ends with the
worker that holds it. An own turn opened under another kind, one read while a platform turn runs, the crossings of an
``engine_turn`` and a ``turn`` frame and one asked for while a version move shuts its engine down are states only the
scripted engine reaches; an own turn going on across a take-over needs a compute that outlives its holder, which no
host-process provider has."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_driving import (
    SESSION_DEADLINE,
    close,
    event,
    events_named,
    lose_the_holder,
    opened,
    state,
    template,
    written_commands,
)
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for, wait_for_async

from ._claude_support import (
    BASH_ALLOWED,
    CLAUDE_CODE,
    DONE,
    ENGINE_SCRIPTS,
    TAKE_OVER_CASE_TIMEOUT,
    claude_session,
    engine_home,
    kind_events,
    lost_with_its_compute,
    model_held,
    play,
    played,
    playing,
    sent_turn,
    session_workspace,
    signed_in,
    steps,
    tool_call,
    turn_ended,
    written_down,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

_ANSWERED = {"event": "message.final", "data": {"text": "answered"}}

#: What Claude Code names as the beginning of a turn a background task's end begins.
_TASK_ENDED = "task-notification"


def _own_turn(kind: str | None, **step: Any) -> dict[str, Any]:
    return {"engine_turn": kind, "turn": [_ANSWERED], **step}


def _background(seconds: int) -> dict[str, Any]:
    """The model's reply that runs a background command that ends after ``seconds``."""
    return tool_call("Bash", command=f"sleep {seconds}", run_in_background=True, description="Wait")


async def _started(api: ApiClient, session_id: str, turn: int) -> dict[str, Any]:
    (started,) = [frame for frame in await events_named(api, session_id, "turn.started") if frame["turn"] == turn]
    return started


async def _errors_at_turn_0(api: ApiClient, session_id: str) -> list[dict[str, Any]]:
    return [frame["data"] for frame in await events_named(api, session_id, "error") if frame["turn"] == 0]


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
@pytest.mark.needs("process:restart", "mutable")
async def test_an_engine_s_turn_running_at_a_take_over_is_lost_with_the_compute_and_ends_once(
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
    lose_the_holder(takeover_stack)

    await lost_with_its_compute(api, session_id, own, llm_stub)
    started = [frame["turn"] for frame in await events_named(api, session_id, "turn.started")]
    assert started[:2] == [number, own]
    assert [frame["turn"] for frame in await events_named(api, session_id, "turn.ended")] == started
    await close(api, session_id)


@pytest.mark.parametrize("kind", ["channel", "human", "an-unknown-word", "unattributed"])
async def test_an_engine_s_turn_opens_under_the_kind_its_frame_names_and_its_number_reaches_the_engine(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], kind: str
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True)
    number = await played(api, session_id, after=[_own_turn(kind)])

    (opened,) = await written_down(engine_home(claude_agent_stack, session_id), "engine-turns", 1)
    own = opened["turn"]
    assert own == number + 1
    ended = await turn_ended(api, session_id, own)
    started = await _started(api, session_id, own)
    assert started["data"]["origin"] == {"source": "engine", "kind": kind}
    assert started["frame_id"]
    assert "origin" not in ended["data"]
    assert await kind_events(api, session_id, own) == [
        ("message.final", {"text": "answered", "structured": None}),
        ("usage", {"input_tokens": None, "output_tokens": None, "cost_usd": None}),
    ]
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_an_engine_turn_read_while_a_platform_turn_runs_is_refused_and_the_turn_goes_on(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    number = await played(api, session_id, [_own_turn("channel"), _ANSWERED])

    (refused,) = await written_down(engine_home(claude_agent_stack, session_id), "engine-turns", 1)
    assert refused["error"] == "a turn is running"
    assert await _errors_at_turn_0(api, session_id) == []
    assert [event for event, _ in await kind_events(api, session_id, number)] == ["message.final", "usage"]
    assert len(await events_named(api, session_id, "turn.started")) == 1
    await close(api, session_id)


async def test_a_turn_frame_crossing_an_unanswered_engine_turn_is_its_answer_and_the_open_opens_nothing(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    """The holder reads the ``engine_turn`` before or after it sent the queued turn's frame, as its reads fall: the
    platform refuses the open at the call, writing nothing, or at its execution, ``turn N ran since the event``."""
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True)
    asked = {"ask": "Go on?", "answer_format": "text"}
    first = await sent_turn(api, session_id, steps([asked], after=[_own_turn("channel")]))
    ask_id = (await event(api, session_id, "ask"))["data"]["ask_id"]
    queued = await api.post(f"/api/sessions/{session_id}/input", json={"text": "queued"})
    assert queued["turn"] is None
    await api.post(f"/api/interactions/{ask_id}/answer", json={"answer": "yes"})

    crossing = first + 1
    assert (await turn_ended(api, session_id, crossing))["data"]["stopped"] is False
    (crossed,) = await written_down(engine_home(claude_agent_stack, session_id), "engine-turns", 1)
    assert crossed == {"engine_id": crossed["engine_id"], "crossed": True}
    _, ran = await written_down(engine_home(claude_agent_stack, session_id), "turns", 2)
    assert (ran["frame"]["turn"], ran["frame"]["input"]["text"]) == (crossing, "queued")
    refusal = {"code": "engine_turn_refused", "message": f"turn {crossing} ran since the event"}
    assert await _errors_at_turn_0(api, session_id) in ([], [refusal])
    assert [frame["turn"] for frame in await events_named(api, session_id, "turn.started")] == [first, crossing]
    await close(api, session_id)


@pytest.mark.needs("store:postgres")
async def test_an_engine_s_turn_asked_for_while_a_version_move_shuts_its_engine_down_is_refused_on_the_new_engine(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    """The engine asks at its shutdown's start and holds the holder inside ``kind.shutdown`` until the case has seen
    the open's command written, so the holder executes it once the engine it was asked on has ended."""
    stack = claude_agent_stack
    api = await signed_in(stack, uniq)
    play(stack, ENGINE_SCRIPTS / "asks_a_turn_at_its_first_shutdown.py")
    agent = await template(api, uniq, kind=CLAUDE_CODE, keep_running=True)
    session_id = await opened(api, agent)
    moved = {"kind": CLAUDE_CODE, "instructions": "Answer in two lines.", "keep_running": True}
    await api.post(f"/api/agents/{agent}/versions", json=moved)
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    home = engine_home(stack, session_id)
    await written_down(home, "asked", 1)

    async def open_written() -> bool:
        return "engine_turn" in written_commands(stack, session_id)

    message = f"session {session_id} never had its engine turn's command written"
    await wait_for_async(open_written, deadline=SESSION_DEADLINE, message=message)
    (home / "released").write_text("released", encoding="utf-8")

    await event(api, session_id, "session.agent_version")
    await event(api, session_id, "error")
    refusal = {"code": "engine_turn_refused", "message": "engine ended before the turn opened"}
    assert await _errors_at_turn_0(api, session_id) == [refusal]
    assert await events_named(api, session_id, "turn.started") == []
    detail = await state(api, session_id, "idle")
    assert (detail["agent_version"], detail["compute"]) == (2, "running")
    await close(api, session_id)
