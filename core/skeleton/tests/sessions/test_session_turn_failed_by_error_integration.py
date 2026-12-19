"""Which ``error`` event fails its turn, on a REAL Postgres and Redis, at both doors a turn runs through.

The kind's ``error`` marked ``fails_turn`` ends its turn's row ``error`` with that event's text and withdraws the asks
pending on it ``failed``; unmarked, the turn goes on after it. The text is the last failure's written under the turn,
the platform's own among them. A stopped turn stays ``aborted``, a work's ``error`` fails no turn, and a holder that
takes the turn up reads its failure from the log.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

import pytest
from tai42_contract.agent_kinds import (
    Acknowledged,
    BackgroundStartedEvent,
    EngineState,
    ErrorEvent,
    FinalMessage,
    KindEvent,
    KindFailure,
    MessageFinalEvent,
    ResolvedInput,
    SessionRuntime,
    TurnRuntime,
    WorkStarted,
)
from tai42_contract.app import tai42_app
from tai42_contract.interactions import AnswerFormat
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until

from tai42_skeleton.interactions.session_ask import SESSION_ANSWER_TOOL
from tai42_skeleton.operations.sessions import stop_session
from tai42_skeleton.sessions.actor import turns
from tai42_skeleton.sessions.lifecycle import register_session_answer_tool

from .conftest import (
    ENGINE_ORIGIN,
    SessionWorld,
    asks_stored,
    call_held_between,
    holder_lost,
    notifications_on_the_real_redis,
    taken_by_the_next_holder,
    turn_row,
)

pytestmark = pytest.mark.integration


def _error(message: str, *, fails_turn: bool = False) -> ErrorEvent:
    return ErrorEvent(data=KindFailure(code="engine_error", message=message, fails_turn=fails_turn))


_GOES_ON = _error("the relay was lost")
_FAILS = _error("the engine's turn failed: boom", fails_turn=True)
_FINAL = MessageFinalEvent(frame_id="f-final", data=FinalMessage(text="done"))

#: Opens a session and runs one turn of it whose kind writes the events, to its ``turn.ended``; the session's id.
Door = Callable[[SessionWorld, Sequence[KindEvent]], Awaitable[str]]


async def _input_turn(world: SessionWorld, events: Sequence[KindEvent]) -> str:
    async def turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        for event in events:
            yield event

    world.kind.turn = turn  # type: ignore[method-assign]
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    return session_id


async def _engine_turn(world: SessionWorld, events: Sequence[KindEvent]) -> str:
    session_id, turn = await world.opened_with_an_engine_turn()
    for event in events:
        await turn.emit(event)
    await turn.end()
    return session_id


_BOTH_DOORS = pytest.mark.parametrize(
    "door", [pytest.param(_input_turn, id="input"), pytest.param(_engine_turn, id="engine")]
)


@_BOTH_DOORS
@pytest.mark.parametrize(
    ("events", "error"),
    [
        pytest.param([_FAILS], _FAILS.data.message, id="failed"),
        pytest.param([_FINAL, _FAILS], _FAILS.data.message, id="failed after a final"),
        pytest.param([_FAILS, _GOES_ON], _FAILS.data.message, id="failed, then an error that fails nothing"),
        pytest.param([_FAILS, _error("and again", fails_turn=True)], "and again", id="failed twice"),
        pytest.param([_GOES_ON, _FINAL], None, id="gone on to its final"),
        pytest.param([_GOES_ON], None, id="gone on to no text"),
    ],
)
async def test_a_turn_fails_by_its_last_error_marked_so_and_by_no_other(
    world: SessionWorld, door: Door, events: Sequence[KindEvent], error: str | None
) -> None:
    session_id = await door(world, events)

    row = await turn_row(session_id, 1)
    assert (row.outcome, row.error) == ("success" if error is None else "error", error)
    logged = [event.data for event in await world.events(session_id) if event.event in {"message.final", "error"}]
    assert logged == [event.data.model_dump(mode="json") for event in events]
    (ended,) = await world.events_named(session_id, "turn.ended")
    assert (ended.data["stopped"], "cause" in ended.data) == (False, False)
    assert await world.events_named(session_id, "session.failed") == []


async def test_a_turn_failed_by_its_kind_and_then_by_the_platform_carries_the_platform_s_text(
    world: SessionWorld,
) -> None:
    async def failing_then_raising(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        yield _FAILS
        raise RuntimeError("the engine broke")

    world.kind.turn = failing_then_raising  # type: ignore[method-assign]
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")

    row = await turn_row(session_id, 1)
    assert (row.outcome, row.error) == ("error", "the engine broke")
    await world.released(session_id)


@pytest.fixture
async def asks_world(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SessionWorld]:
    """The world with the interactions store on the live Redis and the ``session_answer`` continuation registered."""
    notifications_on_the_real_redis(monkeypatch)
    await register_session_answer_tool()
    yield world
    tai42_app.tools.remove_tool(SESSION_ANSWER_TOOL)


async def _withdraw_cause(world: SessionWorld, session_id: str) -> str:
    (withdrawn,) = await world.until_event(session_id, "ask.withdrawn")
    return str(withdrawn.data["cause"])


@pytest.mark.parametrize(("error", "cause"), [(_FAILS, "failed"), (_GOES_ON, "stopped")])
async def test_an_input_turn_s_pending_ask_is_withdrawn_failed_only_where_its_error_fails_the_turn(
    asks_world: SessionWorld, error: ErrorEvent, cause: str
) -> None:
    world = asks_world

    async def asking(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        await rt.ask("go on?", AnswerFormat.TEXT, on_expiry="resume", frame_id="f-ask")
        await park_until(world.kind.hold_turn)
        yield error

    world.kind.turn = asking  # type: ignore[method-assign]
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    await asks_stored(world, session_id)
    world.kind.hold_turn.set()
    await world.until_event(session_id, "turn.ended")

    assert await _withdraw_cause(world, session_id) == cause


@pytest.mark.parametrize(("error", "cause"), [(_FAILS, "failed"), (_GOES_ON, "stopped")])
async def test_an_engine_turn_s_pending_ask_is_withdrawn_failed_only_where_its_error_fails_the_turn(
    asks_world: SessionWorld, error: ErrorEvent, cause: str
) -> None:
    session_id, turn = await asks_world.opened_with_an_engine_turn()
    await turn.ask("go on?", AnswerFormat.TEXT, on_expiry="resume", frame_id="f-ask")
    await asks_stored(asks_world, session_id)
    await turn.emit(error)
    await turn.end()

    assert await _withdraw_cause(asks_world, session_id) == cause


async def test_a_stopped_turn_its_kind_then_failed_stays_aborted_with_no_error(world: SessionWorld) -> None:
    async def failing_at_its_interrupt(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        await park_until(world.kind.hold_turn)
        yield _FAILS

    world.kind.turn = failing_at_its_interrupt  # type: ignore[method-assign]
    session_id = await world.opened()
    await world.turn_held(session_id, "hi")
    await stop_session(session_id)
    (ended,) = await world.until_event(session_id, "turn.ended")

    (error,) = await world.events_named(session_id, "error")
    assert error.data["fails_turn"] is True
    assert ended.data["stopped"] is True
    row = await turn_row(session_id, 1)
    assert (row.outcome, row.error) == ("aborted", None)
    await world.released(session_id)


async def test_a_work_s_error_marked_so_leaves_the_turn_that_started_it_as_it_is(world: SessionWorld) -> None:
    session_id, turn = await world.opened_with_an_engine_turn()
    await turn.emit(BackgroundStartedEvent(frame_id="f-work", data=WorkStarted(work_id="w1", label="w")))
    await world.until_work_open(session_id, "w1")
    await world.runtime.work("w1").emit(_FAILS)
    await turn.end()

    (error,) = await world.events_named(session_id, "error")
    assert (error.turn, error.work_id) == (1, "w1")
    row = await turn_row(session_id, 1)
    assert (row.outcome, row.error) == ("success", None)


async def _attached_mid_turn(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
    return "mid_turn"


async def _ending_with_its_final(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
    yield _FINAL


async def test_an_input_turn_whose_holder_is_lost_after_its_kind_failed_it_ends_failed_under_the_next(
    world: SessionWorld,
) -> None:
    async def failing_then_held(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        yield _FAILS
        await asyncio.Event().wait()

    world.kind.turn = failing_then_held  # type: ignore[method-assign]
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "error")
    await holder_lost(session_id)

    world.kind.turn = _ending_with_its_final  # type: ignore[method-assign]
    world.kind.attach = _attached_mid_turn  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    await world.until_event(session_id, "turn.ended")

    row = await turn_row(session_id, 1)
    assert (row.outcome, row.error) == ("error", _FAILS.data.message)


async def test_an_input_turn_whose_holder_is_lost_after_the_platform_failed_it_ends_failed_under_the_next(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def raising(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        raise RuntimeError("the engine broke")
        yield  # pragma: no cover - makes this a generator

    ending = asyncio.Event()
    with monkeypatch.context() as held:
        held.setattr(turns, "write_turn_end", call_held_between(ending, asyncio.Event(), turns.write_turn_end))
        world.kind.turn = raising  # type: ignore[method-assign]
        session_id = await world.opened()
        await world.send(session_id, "hi")
        await asyncio.wait_for(ending.wait(), WAIT_TIMEOUT_S)
        await holder_lost(session_id)

    world.kind.turn = _ending_with_its_final  # type: ignore[method-assign]
    world.kind.attach = _attached_mid_turn  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    await world.until_event(session_id, "turn.ended")

    row = await turn_row(session_id, 1)
    assert (row.outcome, row.error) == ("error", "the engine broke")


async def test_an_engine_turn_whose_holder_is_lost_after_its_kind_failed_it_ends_failed_under_the_next(
    world: SessionWorld,
) -> None:
    session_id, turn = await world.opened_with_an_engine_turn()
    await turn.emit(_FAILS)
    await holder_lost(session_id)
    taken_up: asyncio.Future[TurnRuntime] = asyncio.get_running_loop().create_future()

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        taken_up.set_result(await rt.open_turn(ENGINE_ORIGIN, "fe1"))
        return "mid_turn"

    world.kind.attach = attach  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    again = await asyncio.wait_for(taken_up, WAIT_TIMEOUT_S)
    await again.emit(_FINAL)
    await again.end()

    row = await turn_row(session_id, 1)
    assert (row.outcome, row.error) == ("error", _FAILS.data.message)
