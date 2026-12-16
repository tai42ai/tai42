"""The end of a ``claude_code`` engine and its faults on the holder's side, its engine and Claude Code real and its
model scripted: an engine killed while its model answers ends the turn ``engine gone`` with no figures, one killed
between turns is the session's error and the next turn starts the next engine, a question and a stop in flight end
with the engine, and a relay the sandbox killed inside a turn is the turn's error. Figures held at a kill (a turn's
``figures`` frame comes with its result), a ``fatal`` of the engine's, a frame the vocabulary refuses, a relay
killed between turns and the engine's own failure between turns are states only the scripted engine reaches."""

from __future__ import annotations

import signal
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_driving import SESSION_DEADLINE, close, event, event_names, events_named, state
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

from ._claude_support import (
    BASH_ALLOWED,
    DONE,
    claude_session,
    engine_daemon,
    engine_tool_results,
    kind_events,
    model_held,
    played,
    playing,
    ran_turn,
    sent_turn,
    signal_engine_daemon,
    signed_in,
    steps,
    told_results,
    tool_call,
    turn_ended,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

_ENGINE_ENDED = "the engine's process ended unexpectedly; the next turn starts it again"
_RELAY_KILLED = (
    "the relay's output passed the sandbox exec bound; set TAI_AGENTS_CLAUDE_EXEC_OUTPUT_BYTES under "
    "TAI_SANDBOX_EXEC_OUTPUT_MAX_BYTES"
)
_NO_FIGURES = {"input_tokens": None, "output_tokens": None, "cost_usd": None}

#: The sandbox's bound of one command's output, under the kind's own bound of a relay.
_SANDBOX_OUTPUT_BYTES = 16384


@pytest.fixture
def small_exec_stack(claude_agent_stack: TaiStack) -> Iterator[TaiStack]:
    """The set's stack whose sandbox kills a command past ``_SANDBOX_OUTPUT_BYTES`` of output."""
    with deployment_settings(claude_agent_stack, {"TAI_SANDBOX_EXEC_OUTPUT_MAX_BYTES": str(_SANDBOX_OUTPUT_BYTES)}):
        yield claude_agent_stack


async def _errors_at_turn_0(api: ApiClient, session_id: str) -> list[dict[str, Any]]:
    return [frame["data"] for frame in await events_named(api, session_id, "error") if frame["turn"] == 0]


async def test_an_engine_killed_while_its_model_answers_ends_the_turn_engine_gone_with_no_figures(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([DONE])
    llm_stub.hold()
    api = await signed_in(claude_agent_stack, uniq)
    session_id = await claude_session(api, uniq)
    number = await sent_turn(api, session_id, "go")
    await model_held(llm_stub)
    signal_engine_daemon(claude_agent_stack, session_id, signal.SIGKILL)

    ended = await turn_ended(api, session_id, number)
    llm_stub.release()
    assert (ended["data"]["stopped"], ended["data"]["cause"]) == (True, "engine gone")
    assert await _errors_at_turn_0(api, session_id) == [{"code": "engine_gone", "message": _ENGINE_ENDED}]
    (logged,) = await events_named(api, session_id, "usage")
    assert logged["data"] == _NO_FIGURES
    await state(api, session_id, "idle")
    assert "session.failed" not in await event_names(api, session_id)
    await close(api, session_id)


async def test_an_engine_killed_between_turns_is_the_session_s_error_and_the_next_turn_starts_the_next_engine(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([DONE, DONE])
    api, session_id, _ = await ran_turn(claude_agent_stack, uniq, keep_running=True)
    first = engine_daemon(claude_agent_stack, session_id)
    assert first is not None
    signal_engine_daemon(claude_agent_stack, session_id, signal.SIGKILL)
    (gone,) = await _gone_errors(api, session_id)
    assert gone == {"code": "engine_gone", "message": _ENGINE_ENDED}
    await state(api, session_id, "idle")

    await turn_ended(api, session_id, await sent_turn(api, session_id, "again"))
    assert engine_daemon(claude_agent_stack, session_id) not in (None, first)
    assert "session.failed" not in await event_names(api, session_id)
    await close(api, session_id)


async def test_a_question_in_flight_at_the_engine_s_end_is_withdrawn_and_nothing_of_it_reaches_the_next_engine(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    question = {
        "question": "Go on?",
        "header": "Go on",
        "options": [{"label": "yes", "description": "Go on"}, {"label": "no", "description": "Stop"}],
        "multiSelect": False,
    }
    llm_stub.script([tool_call("AskUserQuestion", questions=[question]), DONE])
    api = await signed_in(claude_agent_stack, uniq)
    session_id = await claude_session(api, uniq)
    number = await sent_turn(api, session_id, "ask")
    ask_id = (await event(api, session_id, "ask"))["data"]["ask_id"]
    signal_engine_daemon(claude_agent_stack, session_id, signal.SIGKILL)

    await turn_ended(api, session_id, number)
    withdrawn = await event(api, session_id, "ask.withdrawn")
    assert withdrawn["data"] == {"ask_id": ask_id, "cause": "engine gone"}
    await turn_ended(api, session_id, await sent_turn(api, session_id, "again"))
    _, next_turn = llm_stub.message_turns
    assert told_results(next_turn) == []
    await close(api, session_id)


async def test_a_stop_in_flight_at_the_engine_s_end_leaves_the_turn_stopped_by_its_stop(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([DONE, DONE])
    llm_stub.hold()
    api = await signed_in(claude_agent_stack, uniq)
    session_id = await claude_session(api, uniq)
    number = await sent_turn(api, session_id, "go")
    await model_held(llm_stub)
    # The engine stopped takes the stop's interrupt in and answers nothing until its kill.
    signal_engine_daemon(claude_agent_stack, session_id, signal.SIGSTOP)
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": number}
    signal_engine_daemon(claude_agent_stack, session_id, signal.SIGKILL)

    ended = await turn_ended(api, session_id, number)
    llm_stub.release()
    assert ended["data"]["stopped"] is True
    assert "cause" not in ended["data"]
    await state(api, session_id, "idle")
    await turn_ended(api, session_id, await sent_turn(api, session_id, "again"))
    await close(api, session_id)


def _printing(count: int, size: int) -> dict[str, Any]:
    """The model's reply that runs ``count`` commands at once, the ``n``-th printing ``size`` digits ``n``."""
    calls = [
        tool_call("Bash", command=f"printf '{n}%.0s' $(seq {size})", description=f"Print {n}")["tool_call"]
        for n in range(count)
    ]
    return {"tool_calls": calls}


@pytest.mark.needs("process:restart", "mutable")
async def test_a_relay_the_sandbox_killed_inside_a_turn_is_the_turn_s_error_and_the_turn_goes_on(
    small_exec_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([_printing(10, 3000), {"content": "printed"}])
    api, session_id, number = await ran_turn(small_exec_stack, uniq, kind_settings=BASH_ALLOWED)

    events = await kind_events(api, session_id, number)
    results = sorted(data["result"] for name, data in events if name == "tool.result")
    assert results == sorted(str(n) * 3000 for n in range(10))
    assert ("error", {"code": "relay_killed", "message": _RELAY_KILLED}) in events
    assert events[-1][0] == "usage"
    await state(api, session_id, "idle")
    await close(api, session_id)


async def _gone_errors(api: ApiClient, session_id: str) -> list[dict[str, Any]]:
    """The ``engine_gone`` errors at turn 0, once one is logged."""

    async def logged() -> list[dict[str, Any]] | None:
        gone = [error for error in await _errors_at_turn_0(api, session_id) if error["code"] == "engine_gone"]
        return gone or None

    return await wait_for_async(
        logged, deadline=SESSION_DEADLINE, message=f"session {session_id} never lost its engine"
    )


async def test_an_engine_killed_inside_a_turn_ends_it_engine_gone_with_the_figures_it_held(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    figures = {"figures": {"input_tokens": 10, "output_tokens": 2, "cost_usd": 0.25}}
    number = await sent_turn(api, session_id, steps([figures, {"exit": 1}]))

    ended = await turn_ended(api, session_id, number)
    assert (ended["data"]["stopped"], ended["data"]["cause"]) == (True, "engine gone")
    (logged,) = await events_named(api, session_id, "usage")
    assert (logged["data"]["input_tokens"], logged["data"]["output_tokens"], logged["data"]["cost_usd"]) == (
        10,
        2,
        0.25,
    )
    assert "frame_id" in logged
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_an_engine_s_fatal_inside_a_turn_is_the_text_of_its_end(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    number = await sent_turn(api, session_id, steps([{"fatal": "the vendor's process failed"}]))

    assert (await turn_ended(api, session_id, number))["data"]["cause"] == "engine gone"
    (gone,) = await _errors_at_turn_0(api, session_id)
    assert gone["code"] == "engine_gone"
    assert gone["message"].startswith("RuntimeError: the vendor's process failed")
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_frame_the_vocabulary_refuses_inside_a_turn_ends_it_with_the_protocol_s_error(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    number = await sent_turn(api, session_id, steps([{"event": "acme.unknown", "data": {}}]))

    await turn_ended(api, session_id, number)
    (error, usage) = await kind_events(api, session_id, number)
    assert error[0] == "error"
    assert error[1]["code"] == "engine_protocol"
    assert error[1]["message"].startswith("an event the vocabulary refuses: ")
    assert "acme.unknown" in error[1]["message"]
    assert usage == ("usage", _NO_FIGURES)
    assert "session.failed" not in await event_names(api, session_id)
    await close(api, session_id)


async def test_a_frame_the_vocabulary_refuses_between_turns_fails_the_session_with_the_protocol_s_text(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True)
    number = await played(api, session_id, after=[{"event": "acme.unknown", "data": {}}])

    failed = await event(api, session_id, "session.failed")
    assert failed["data"]["code"] == "engine_protocol"
    assert failed["data"]["message"].startswith("an event the vocabulary refuses: ")
    assert [name for name, _ in await kind_events(api, session_id, number)] == ["usage"]
    await state(api, session_id, "failed", compute="none")
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_relay_the_sandbox_killed_between_turns_fails_the_session_with_its_text(
    small_exec_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(small_exec_stack, uniq, keep_running=True)
    await played(api, session_id, after=engine_tool_results(10, 3000))

    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "relay_killed", "message": _RELAY_KILLED}
    await state(api, session_id, "failed", compute="none")
    await close(api, session_id)


async def test_the_engine_s_resume_failure_between_turns_fails_the_session_with_its_text(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True)
    message = "the session's conversation could not be resumed: acme.jsonl is not a transcript"
    await played(api, session_id, after=[{"fail": "resume_failed", "message": message}])

    failed = await event(api, session_id, "session.failed")
    assert (failed["turn"], failed["data"]) == (0, {"code": "resume_failed", "message": message})
    await state(api, session_id, "failed", compute="none")
    await close(api, session_id)
