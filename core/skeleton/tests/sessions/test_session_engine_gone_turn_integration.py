"""The kind's report of its engine's end during a turn, on a REAL Postgres and Redis: the turn ended as a stop ends it,
its cause ``engine gone``, the loss and the session's one ``error`` in its ``turn.ended`` write, and one end in either
order of the report and another door that stops the turn.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Collection, Sequence
from typing import Any

import pytest
from tai42_contract.agent_kinds import (
    BackgroundStartedEvent,
    KindEvent,
    MessageDeltaEvent,
    MessageText,
    ResolvedInput,
    SessionRuntime,
    TurnUsage,
    UsageEvent,
    WorkStarted,
)
from tai42_contract.app import tai42_app
from tai42_contract.interactions import AnswerFormat
from tai42_contract.media_formats import ConversionLine
from tai42_contract.states import StateContext
from tai42_kit.time_testing import park_until, poll_until
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.interactions.continuation_dispatch import EXPIRY_ANSWERED_BY
from tai42_skeleton.interactions.session_ask import SESSION_ANSWER_TOOL
from tai42_skeleton.operations.sessions import stop_session
from tai42_skeleton.runs.chokepoint import resume_origin
from tai42_skeleton.sessions.actor import turns
from tai42_skeleton.sessions.actor.failure import Ending
from tai42_skeleton.sessions.actor.held import HeldSession, RunningTurn
from tai42_skeleton.sessions.actor.turn_end import TurnEnd
from tai42_skeleton.sessions.answer_continuation import session_answer
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.sessions.lifecycle import register_session_answer_tool
from tai42_skeleton.sessions.log import LoggedEvent

from .conftest import (
    SessionWorld,
    asks_stored,
    commands_taken_and_done,
    notifications_on_the_real_redis,
    turn_row,
    until_commands_done,
)

pytestmark = pytest.mark.integration

#: What the kind reports as its engine's end in these tests.
GONE = "process exited"


@pytest.fixture
async def asks_world(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SessionWorld]:
    """The world with the interactions store on the live Redis and the ``session_answer`` continuation registered."""
    notifications_on_the_real_redis(monkeypatch)
    await register_session_answer_tool()
    yield world
    tai42_app.tools.remove_tool(SESSION_ANSWER_TOOL)


def _interrupt_recorded_only(world: SessionWorld) -> None:
    """Have ``kind.interrupt`` record its call and leave the turn held: the test ends the turn's events."""

    async def interrupt(rt: SessionRuntime) -> None:
        world.kind.calls.append("interrupt")

    world.kind.interrupt = interrupt  # type: ignore[method-assign]


def _the_end_write(events: list[LoggedEvent]) -> list[LoggedEvent]:
    """The events of the last ``turn.ended``'s write: those logged at that write's transaction time."""
    at = next(event.at for event in reversed(events) if event.event == "turn.ended")
    return [event for event in events if event.at == at]


def _loss_and_error(events: list[LoggedEvent]) -> list[tuple[str, int, str | None, dict[str, Any]]]:
    return [
        (event.event, event.turn, event.work_id, event.data)
        for event in events
        if event.event in {"background.lost", "error"}
    ]


async def _fire_expiry(session_id: str, ask_id: str) -> None:
    """Run the ask's expiry as the machinery runs it: in the context the ask was raised in."""
    context = StateContext(door="continuation", candidates=None, thread=session_id, run=None)
    with state_context(context), resume_origin(ask_id):
        await session_answer(ask_id, {"answer": None, "reply_to": None, "params": None}, EXPIRY_ANSWERED_BY)


async def _withdrawals(world: SessionWorld, session_id: str) -> list[dict[str, Any]]:
    return [event.data for event in await world.events_named(session_id, "ask.withdrawn")]


async def test_a_report_inside_an_input_s_turn_ends_it_stopped_with_the_loss_and_the_error_in_its_end_write(
    asks_world: SessionWorld,
) -> None:
    world = asks_world
    session_id = await world.opened()
    world.kind.start_work = "w1"
    await world.send(session_id, "first")
    await world.until_event(session_id, "turn.ended")
    await world.idle(session_id)
    world.kind.start_work = None
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "confirm", "on_expiry": "resume"}
    await world.turn_held(session_id, "second", turn=2)
    (asked,) = await asks_stored(world, session_id)

    await world.runtime.engine_gone(GONE)

    await world.until_event(session_id, "turn.ended", count=2)
    assert "interrupt" in world.kind.calls
    end = _the_end_write(await world.events(session_id))
    assert [(event.event, event.turn) for event in end] == [
        ("ask.withdrawn", 2),
        ("turn.ended", 2),
        ("background.lost", 1),
        ("error", 0),
    ]
    withdrawn, ended, _, _ = end
    assert withdrawn.data == {"ask_id": asked.data["ask_id"], "cause": "engine gone"}
    assert {key: ended.data[key] for key in ("stopped", "cause")} == {"stopped": True, "cause": "engine gone"}
    assert _loss_and_error(end) == [
        ("background.lost", 1, "w1", {"work_id": "w1", "cause": "engine gone"}),
        ("error", 0, None, {"code": "engine_gone", "message": GONE}),
    ]
    assert (await turn_row(session_id, 2)).outcome == "aborted"
    await world.until_kind_called("shutdown")
    await world.released(session_id)
    assert await world.state(session_id) == "idle"
    assert "session.failed" not in await world.event_names(session_id)


async def test_a_report_after_the_turn_started_write_and_before_its_launch_ends_it_with_no_kind_turn(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolve_attachments = turns.resolve_attachments

    async def reported_then_resolved(
        held: HeldSession, number: int, body: ShapedInput, lines: Sequence[ConversionLine], gone: Collection[str]
    ) -> ResolvedInput:
        await world.runtime.engine_gone(GONE)
        return await resolve_attachments(held, number, body, lines, gone)

    monkeypatch.setattr(turns, "resolve_attachments", reported_then_resolved)
    session_id = await world.opened()
    answer = await world.send(session_id, "deploy")

    assert answer["turn"] == 1
    await world.until_event(session_id, "turn.ended")
    end = _the_end_write(await world.events(session_id))
    assert [event.event for event in end] == ["turn.ended", "error"]
    assert {key: end[0].data[key] for key in ("stopped", "cause")} == {"stopped": True, "cause": "engine gone"}
    errors = [event.data for event in await world.events_named(session_id, "error")]
    assert errors == [{"code": "engine_gone", "message": GONE}]
    assert [call for call in world.kind.calls if call.startswith("turn ")] == []
    assert (await turn_row(session_id, 1)).outcome == "aborted"
    await world.until_kind_called("shutdown")
    await world.released(session_id)
    assert await world.state(session_id) == "idle"


@pytest.mark.parametrize("figures", [(None, None, None), (3, 5, 0.25)], ids=["null", "figures"])
async def test_a_turn_the_engine_s_end_cut_takes_its_frameless_usage_onto_its_row(
    world: SessionWorld, figures: tuple[int | None, int | None, float | None]
) -> None:
    reported = TurnUsage(input_tokens=figures[0], output_tokens=figures[1], cost_usd=figures[2])

    async def turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        world.kind.calls.append(f"turn {turn_input.text}")
        yield MessageDeltaEvent(frame_id="f1", data=MessageText(text="echo"))
        await park_until(world.kind.hold_turn)
        yield UsageEvent(data=reported)

    world.kind.turn = turn  # type: ignore[method-assign,assignment]
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")

    await world.runtime.engine_gone(GONE)

    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.data["cause"] == "engine gone"
    (usage,) = await world.events_named(session_id, "usage")
    assert (usage.frame_id, usage.data) == (None, reported.model_dump())
    row = await turn_row(session_id, 1)
    assert (row.input_tokens, row.output_tokens, row.cost_usd) == figures
    errors = [event.data for event in await world.events_named(session_id, "error")]
    assert errors == [{"code": "engine_gone", "message": GONE}]


async def test_a_report_inside_an_engine_turn_ends_it_at_its_end_with_the_loss_and_the_engine_started_again(
    world: SessionWorld,
) -> None:
    session_id, turn = await world.opened_with_an_engine_turn()
    await turn.emit(BackgroundStartedEvent(frame_id="fe2", data=WorkStarted(work_id="w1", label="w")))

    await world.runtime.engine_gone(GONE)

    await world.until_kind_called("interrupt")
    await turn.emit(UsageEvent(data=TurnUsage(input_tokens=None, output_tokens=None, cost_usd=None)))
    await turn.end()
    end = _the_end_write(await world.events(session_id))
    assert [event.event for event in end] == ["turn.ended", "background.lost", "error"]
    assert {key: end[0].data[key] for key in ("stopped", "cause")} == {"stopped": True, "cause": "engine gone"}
    assert _loss_and_error(end) == [
        ("background.lost", 1, "w1", {"work_id": "w1", "cause": "engine gone"}),
        ("error", 0, None, {"code": "engine_gone", "message": GONE}),
    ]
    row = await turn_row(session_id, 1)
    assert (row.outcome, row.cost_usd) == ("aborted", None)

    async def started_again() -> bool:
        return world.kind.calls.count("start") == 2

    await poll_until(started_again)
    assert await world.state(session_id) == "idle"


async def test_a_report_after_the_turn_s_end_write_read_it_is_written_as_one_between_turns(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_turn_end = turns.write_turn_end

    async def reported_after_the_write(
        held: HeldSession, turn: RunningTurn, read_end: Callable[[], TurnEnd], *, also: Ending | None = None
    ) -> None:
        await write_turn_end(held, turn, read_end, also=also)
        await world.runtime.engine_gone(GONE)

    monkeypatch.setattr(turns, "write_turn_end", reported_after_the_write)
    session_id = await world.opened(keep_running=True)
    await world.send(session_id, "hi")

    (error,) = await world.until_event(session_id, "error")
    (ended,) = await world.events_named(session_id, "turn.ended")
    assert ended.data["stopped"] is False
    assert "cause" not in ended.data
    assert error.data == {"code": "engine_gone", "message": GONE}
    assert error.at != ended.at
    assert "interrupt" not in world.kind.calls


async def test_a_report_after_the_turn_s_events_ended_and_before_its_end_write_ends_it_stopped_engine_gone(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_turn_end = turns.write_turn_end

    async def reported_before_the_write(
        held: HeldSession, turn: RunningTurn, read_end: Callable[[], TurnEnd], *, also: Ending | None = None
    ) -> None:
        await world.runtime.engine_gone(GONE)
        await write_turn_end(held, turn, read_end, also=also)

    monkeypatch.setattr(turns, "write_turn_end", reported_before_the_write)
    session_id = await world.opened(keep_running=True)
    await world.send(session_id, "hi")

    await world.until_event(session_id, "turn.ended")
    end = _the_end_write(await world.events(session_id))
    assert [event.event for event in end] == ["turn.ended", "error"]
    assert {key: end[0].data.get(key) for key in ("stopped", "cause")} == {"stopped": True, "cause": "engine gone"}
    assert _loss_and_error(end) == [("error", 0, None, {"code": "engine_gone", "message": GONE})]
    assert (await turn_row(session_id, 1)).outcome == "aborted"
    assert "interrupt" not in world.kind.calls


async def test_a_report_while_a_stop_ends_the_turn_adds_the_loss_and_the_error_to_the_stop_s_end(
    world: SessionWorld,
) -> None:
    _interrupt_recorded_only(world)
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    await stop_session(session_id)
    await world.until_kind_called("interrupt")

    await world.runtime.engine_gone(GONE)
    world.kind.hold_turn.set()

    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.data["stopped"] is True
    assert "cause" not in ended.data
    end = _the_end_write(await world.events(session_id))
    assert [event.event for event in end] == ["turn.ended", "error"]
    assert end[-1].data == {"code": "engine_gone", "message": GONE}
    assert world.kind.calls.count("interrupt") == 1


async def test_a_stop_read_while_a_report_ends_the_turn_is_done_with_one_end_named_engine_gone(
    asks_world: SessionWorld,
) -> None:
    world = asks_world
    _interrupt_recorded_only(world)
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "confirm", "on_expiry": "resume"}
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    (asked,) = await asks_stored(world, session_id)

    await world.runtime.engine_gone(GONE)
    await world.until_kind_called("interrupt")
    assert await stop_session(session_id) == {"turn": 1}
    await until_commands_done(world, session_id, "stop")
    world.kind.hold_turn.set()

    (ended,) = await world.until_event(session_id, "turn.ended")
    assert {key: ended.data[key] for key in ("stopped", "cause")} == {"stopped": True, "cause": "engine gone"}
    assert await _withdrawals(world, session_id) == [{"ask_id": asked.data["ask_id"], "cause": "engine gone"}]
    assert await commands_taken_and_done(session_id, "stop") == [(True, True)]
    assert world.kind.calls.count("interrupt") == 1


async def test_a_report_while_an_ask_expired_with_kill_ends_the_turn_keeps_the_kill_s_cause(
    asks_world: SessionWorld,
) -> None:
    world = asks_world
    _interrupt_recorded_only(world)
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "confirm", "on_expiry": "kill"}
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    (asked,) = await asks_stored(world, session_id)
    second = await world.runtime.ask("and then?", AnswerFormat.TEXT, on_expiry="resume", frame_id="f-second")
    await _fire_expiry(session_id, asked.data["ask_id"])
    await world.until_kind_called("interrupt")

    await world.runtime.engine_gone(GONE)
    world.kind.hold_turn.set()

    (ended,) = await world.until_event(session_id, "turn.ended")
    assert {key: ended.data[key] for key in ("stopped", "cause")} == {"stopped": True, "cause": "ask expired"}
    assert await _withdrawals(world, session_id) == [{"ask_id": second, "cause": "stopped"}]
    end = _the_end_write(await world.events(session_id))
    assert [event.event for event in end] == ["ask.withdrawn", "turn.ended", "error"]
    assert end[-1].data == {"code": "engine_gone", "message": GONE}
    assert world.kind.calls.count("interrupt") == 1


async def test_an_ask_expired_with_kill_while_a_report_ends_the_turn_adds_no_second_end(
    asks_world: SessionWorld,
) -> None:
    world = asks_world
    _interrupt_recorded_only(world)
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "confirm", "on_expiry": "kill"}
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    (asked,) = await asks_stored(world, session_id)
    second = await world.runtime.ask("and then?", AnswerFormat.TEXT, on_expiry="resume", frame_id="f-second")

    await world.runtime.engine_gone(GONE)
    await world.until_kind_called("interrupt")
    await _fire_expiry(session_id, asked.data["ask_id"])
    await world.until_event(session_id, "ask.expired")
    world.kind.hold_turn.set()

    (ended,) = await world.until_event(session_id, "turn.ended")
    assert {key: ended.data[key] for key in ("stopped", "cause")} == {"stopped": True, "cause": "engine gone"}
    assert await _withdrawals(world, session_id) == [{"ask_id": second, "cause": "engine gone"}]
    assert world.kind.calls.count("interrupt") == 1
    assert world.kind.answers == []
