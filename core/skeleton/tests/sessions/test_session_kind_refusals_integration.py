"""What a kind hands the platform and Postgres refuses, on a REAL Postgres and Redis: it is refused to the kind, nothing
of it written and nothing run, and the session goes on; a turn whose kind does not catch the refusal ends with an error.

They run on the live backends of the harness in ``conftest.py``.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.agent_kinds import (
    EngineOrigin,
    ErrorEvent,
    FinalMessage,
    KindEvent,
    KindFailure,
    MessageFinalEvent,
    ResolvedInput,
    RuntimeRefused,
    SessionRuntime,
)
from tai42_contract.app import tai42_app
from tai42_contract.interactions import AnswerFormat
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.interactions.session_ask import SESSION_ANSWER_TOOL
from tai42_skeleton.sessions.actor.running_holders import held_here
from tai42_skeleton.sessions.lifecycle import register_session_answer_tool
from tai42_skeleton.sessions.store import read_record

from .conftest import ENGINE_ORIGIN, SessionWorld, notifications_on_the_real_redis, turn_row

pytestmark = pytest.mark.integration

_REFUSED = "cut\x00off"
_CAUSE = "cannot be recorded: a NUL character is not stored"


@pytest.fixture
async def asking_tool(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """A tool in every session's reach that asks what it is given, over the live interactions store."""
    notifications_on_the_real_redis(monkeypatch)
    await register_session_answer_tool()

    @tai42_app.tools.tool(force=True)
    async def refused_probe_asks(question: str, payload: dict[str, Any] | None = None) -> Any:
        """Ask ``question``."""
        return await tai42_app.interactions.ask(question, payload=payload)

    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["refused_probe_*"]')
    reset_all_settings()
    try:
        yield "refused_probe_asks"
    finally:
        tai42_app.tools.remove_tool("refused_probe_asks")
        tai42_app.tools.remove_tool(SESSION_ANSWER_TOOL)


async def _with_open_work(world: SessionWorld) -> tuple[str, SessionRuntime]:
    """A session held running whose first turn started the open work ``w1``: its id and its runtime."""
    session_id = await world.opened(keep_running=True)
    runtime = world.runtime
    world.kind.start_work = "w1"
    await world.send(session_id, "work")
    await world.until_event(session_id, "turn.ended")
    await world.until_work_open(session_id, "w1")
    return session_id, runtime


@pytest.mark.parametrize("acting", ["turn", "engine turn", "open work"])
async def test_a_bridge_call_whose_id_the_log_refuses_is_refused_and_its_tool_is_not_run(
    world: SessionWorld, asking_tool: str, acting: str
) -> None:
    if acting == "turn":
        world.kind.bridge_calls = [(_REFUSED, asking_tool, {"question": "go on?"})]
        session_id = await world.opened()
        await world.send(session_id, "call")
        await world.until_event(session_id, "turn.ended")
        (error,) = await world.events_named(session_id, "error")
        assert error.data == {"code": "turn_failed", "message": f"the call's id {_CAUSE}", "fails_turn": True}
        assert (await turn_row(session_id, 1)).outcome == "error"
    else:
        if acting == "engine turn":
            session_id, turn = await world.opened_with_an_engine_turn()
            bridge = turn.bridge
        else:
            session_id, runtime = await _with_open_work(world)
            bridge = runtime.work("w1").bridge
        with pytest.raises(RuntimeRefused, match=re.escape(f"the call's id {_CAUSE}")):
            await bridge.call(_REFUSED, asking_tool, {"question": "go on?"})
        assert held_here(session_id) is not None
    names = await world.event_names(session_id)
    assert {"bridge.call", "bridge.result", "ask"}.isdisjoint(names)


@pytest.mark.parametrize(
    ("origin", "frame_id", "named"),
    [
        pytest.param(EngineOrigin(kind=_REFUSED), "fe1", "the turn's origin kind", id="origin kind"),
        pytest.param(ENGINE_ORIGIN, _REFUSED, "the turn's frame_id", id="frame_id"),
    ],
)
async def test_an_engine_turn_opened_on_what_the_log_refuses_is_refused_and_the_next_one_opens(
    world: SessionWorld, origin: EngineOrigin, frame_id: str, named: str
) -> None:
    session_id = await world.opened(keep_running=True)
    with pytest.raises(RuntimeRefused, match=re.escape(f"{named} {_CAUSE}")):
        await world.runtime.open_turn(origin, frame_id)
    assert "turn.started" not in await world.event_names(session_id)
    assert (await world.runtime.open_turn(ENGINE_ORIGIN, "fe2")).turn == 1


async def test_an_engine_turn_ended_with_an_origin_kind_the_log_refuses_runs_on_until_it_is_ended(
    world: SessionWorld,
) -> None:
    session_id = await world.opened(keep_running=True)
    turn = await world.runtime.open_turn(EngineOrigin(kind=None), "fe1")
    with pytest.raises(RuntimeRefused, match=re.escape(f"the turn's origin kind {_CAUSE}")):
        await turn.end(_REFUSED)
    assert "turn.ended" not in await world.event_names(session_id)
    await turn.end("tick")
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.data["origin"] == {"source": "engine", "kind": "tick"}


_FORM = {"type": "object", "properties": {"a": {"type": "string", "title": _REFUSED}}}


@pytest.mark.parametrize(
    "asked",
    [
        pytest.param({"question": _REFUSED}, id="question"),
        pytest.param({"answer_format": "select", "options": [_REFUSED, "b"]}, id="options"),
        pytest.param({"answer_format": "form", "schema": _FORM}, id="schema"),
        pytest.param({"frame_id": _REFUSED}, id="frame_id"),
    ],
)
async def test_a_kind_s_ask_the_log_refuses_is_refused_to_it_and_its_turn_goes_on(
    world: SessionWorld, asking_tool: str, asked: dict[str, Any]
) -> None:
    refusals: list[str] = []

    async def asking(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        words = {"question": "go on?", "answer_format": "text", "on_expiry": "resume", "frame_id": "fe1", **asked}
        try:
            await rt.ask(**words)
        except RuntimeRefused as refusal:
            refusals.append(str(refusal))
        yield MessageFinalEvent(frame_id="fe2", data=FinalMessage(text="done"))

    world.kind.turn = asking  # type: ignore[method-assign]
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")

    assert refusals == [f"the ask {_CAUSE}"]
    assert {"ask", "error"}.isdisjoint(await world.event_names(session_id))
    assert (await turn_row(session_id, 1)).outcome == "success"
    await world.released(session_id)


async def test_an_open_work_s_ask_the_log_refuses_is_refused_to_it(world: SessionWorld, asking_tool: str) -> None:
    session_id, runtime = await _with_open_work(world)
    with pytest.raises(RuntimeRefused, match=re.escape(f"the ask {_CAUSE}")):
        await runtime.work("w1").ask(_REFUSED, AnswerFormat.TEXT, on_expiry="resume", frame_id="fe1")
    assert "ask" not in await world.event_names(session_id)
    assert held_here(session_id) is not None


@pytest.mark.parametrize("acting", ["turn", "open work"])
@pytest.mark.parametrize(
    "asked",
    [
        pytest.param({"question": _REFUSED}, id="question"),
        pytest.param({"question": "go on?", "payload": {"a": _REFUSED}}, id="payload"),
    ],
)
async def test_a_tool_s_ask_the_log_refuses_is_refused_to_the_tool_and_its_call_ends(
    world: SessionWorld, asking_tool: str, acting: str, asked: dict[str, Any]
) -> None:
    if acting == "turn":
        world.kind.bridge_calls = [("c-1", asking_tool, asked)]
        session_id = await world.opened()
        await world.send(session_id, "call")
        await world.until_event(session_id, "turn.ended")
        (answered,) = world.kind.bridge_results
    else:
        session_id, runtime = await _with_open_work(world)
        answered = await runtime.work("w1").bridge.call("c-1", asking_tool, asked)
    assert answered.ok is False
    assert f"the ask {_CAUSE}" in str(answered.error)
    (result,) = await world.events_named(session_id, "bridge.result")
    assert (result.data["ok"], result.data["error"]) == (False, answered.error)
    assert "ask" not in await world.event_names(session_id)
    assert (await turn_row(session_id, 1)).outcome == "success"


_BAD_CODE = KindFailure(code="cut\x00off", message="broken")
_HELD_TEXT = "the log cannot hold: a NUL character is not stored"


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(ErrorEvent(data=_BAD_CODE), id="error"),
        pytest.param(ErrorEvent(data=_BAD_CODE.model_copy(update={"fails_turn": True})), id="error failing its turn"),
        pytest.param(MessageFinalEvent(frame_id="fe1", data=FinalMessage(text="cut\x00off")), id="message.final"),
        pytest.param(MessageFinalEvent(frame_id="cut\x00off", data=FinalMessage(text="done")), id="frame_id"),
    ],
)
async def test_a_kind_s_event_the_log_refuses_ends_its_turn_with_the_refusal(
    world: SessionWorld, event: KindEvent
) -> None:
    async def emitting(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        yield event

    world.kind.turn = emitting  # type: ignore[method-assign]
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")

    (error,) = await world.events_named(session_id, "error")
    refusal = f"kind {world.kind.name} emitted {event.event} {_HELD_TEXT}"
    assert error.data == {"code": "event_refused", "message": refusal, "fails_turn": True}
    row = await turn_row(session_id, 1)
    assert (row.outcome, row.error) == ("error", refusal)
    await world.released(session_id)


async def test_an_open_work_s_event_the_log_refuses_is_the_work_s_error_and_leaves_it_open(
    world: SessionWorld,
) -> None:
    session_id = await world.opened(keep_running=True)
    runtime = world.runtime
    world.kind.start_work = "w1"
    await world.send(session_id, "work")
    await world.until_event(session_id, "turn.ended")
    await runtime.work("w1").emit(ErrorEvent(data=_BAD_CODE))

    (error,) = await world.until_event(session_id, "error")
    assert (error.data["code"], error.turn, error.work_id) == ("event_refused", 1, "w1")
    assert "fails_turn" not in error.data
    assert (await turn_row(session_id, 1)).outcome == "success"
    record = await read_record(session_id)
    assert record is not None
    assert list(record.open_work) == ["w1"]


async def test_an_engine_turn_s_event_the_log_refuses_fails_the_turn_at_its_end_and_leaves_it_running(
    world: SessionWorld,
) -> None:
    session_id, turn = await world.opened_with_an_engine_turn()
    await turn.emit(ErrorEvent(data=_BAD_CODE))

    (error,) = await world.until_event(session_id, "error")
    assert (error.data["code"], error.turn) == ("event_refused", 1)
    assert await world.events_named(session_id, "turn.ended") == []
    await turn.end()
    await world.until_event(session_id, "turn.ended")
    row = await turn_row(session_id, 1)
    assert (row.outcome, row.error) == ("error", error.data["message"])


async def test_a_kind_s_failure_whose_code_the_queue_refuses_is_refused_to_it_and_ends_its_turn_with_an_error(
    world: SessionWorld,
) -> None:
    async def failing(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        await rt.fail("cut\x00off", "broken")
        yield ErrorEvent(data=_BAD_CODE)  # pragma: no cover - makes this a generator

    world.kind.turn = failing  # type: ignore[method-assign]
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")

    (error,) = await world.events_named(session_id, "error")
    refusal = "the failure's code cannot be recorded: a NUL character is not stored"
    assert error.data == {"code": "turn_failed", "message": refusal, "fails_turn": True}
    assert (await turn_row(session_id, 1)).outcome == "error"
    await world.released(session_id)
