"""A take-over that finds the engine gone, on a REAL Postgres and Redis: ``attach``'s own ``gone`` and the kind's report
of its engine's end during ``attach``, read as ``gone`` whatever the member returns, each closing the open work as lost
with the session's one ``error``; then the one rule: the engine brought up again with ``keep_running``, else
``kind.shutdown`` called where an end was written. A report once ``attach`` returned is kept on the turn the take-over
holds open and written in that turn's end write, whichever door ends it.

They run on the live backends of the harness in ``conftest.py``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.agent_kinds import Acknowledged, EngineState, SessionRuntime, TurnRuntime
from tai42_kit.time_testing import poll_until

from tai42_skeleton.sessions.actor import opening
from tai42_skeleton.sessions.actor.compute import compute_state
from tai42_skeleton.sessions.actor.running_holders import _HOLDERS
from tai42_skeleton.sessions.log import LoggedEvent
from tai42_skeleton.sessions.store import read_record

from .conftest import (
    ENGINE_ORIGIN,
    SessionWorld,
    commands_taken_and_done,
    hold_ended,
    holder_lost,
    taken_by_the_next_holder,
    turn_held_open,
    until_commands_done,
)

pytestmark = pytest.mark.integration

#: The ``error``'s message of a take-over whose ``attach`` answered ``gone`` of itself with work open.
TAKEN_OVER_GONE = "the engine was gone when the session was taken over; its open work is lost"

#: What the kind reports as its engine's end in these tests.
GONE = "process exited"


def _attach_answering(world: SessionWorld, answer: EngineState, *reports: str) -> None:
    """Have the kind's ``attach`` report each of ``reports`` as its engine's end, then answer ``answer``."""

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        world.kind.calls.append("attach")
        for message in reports:
            await rt.engine_gone(message)
        return answer

    world.kind.attach = attach  # type: ignore[method-assign]


async def _work_left_open(world: SessionWorld, **body: object) -> str:
    """A session opened with ``body`` whose first turn left the work ``w1`` open, its record back to ``idle``."""
    session_id = await world.opened(**body)
    world.kind.start_work = "w1"
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    await world.idle(session_id)
    world.kind.start_work = None
    return session_id


async def _taken_over(world: SessionWorld, session_id: str) -> None:
    """The session's holder lost and the next holder's take-over begun: its ``attach`` called."""
    await holder_lost(session_id)
    await taken_by_the_next_holder(session_id)
    await world.until_kind_called("attach")


def _after_attach(world: SessionWorld, call: str) -> int:
    calls = world.kind.calls
    return calls[calls.index("attach") :].count(call)


async def _the_one_rule_decided(world: SessionWorld, *, keep_running: bool) -> None:
    """Wait for the one rule's act after ``attach``: the engine started again with ``keep_running``, else
    ``kind.shutdown`` called; the other never called."""
    done, not_done = ("start", "shutdown") if keep_running else ("shutdown", "start")
    await poll_until(lambda: _after_attach(world, done) == 1)
    assert _after_attach(world, not_done) == 0


async def _engine_gone_errors(world: SessionWorld, session_id: str) -> list[dict[str, object]]:
    return [
        event.data for event in await world.events_named(session_id, "error") if event.data["code"] == "engine_gone"
    ]


async def _losses(world: SessionWorld, session_id: str) -> list[dict[str, object]]:
    return [event.data for event in await world.events_named(session_id, "background.lost")]


async def _open_work(session_id: str) -> dict[str, int]:
    record = await read_record(session_id)
    assert record is not None
    return record.open_work


async def test_attach_s_own_gone_with_work_open_closes_it_as_lost_with_the_platform_s_text(world: SessionWorld) -> None:
    session_id = await _work_left_open(world)
    _attach_answering(world, "gone")
    await _taken_over(world, session_id)
    await world.released(session_id)
    assert await _losses(world, session_id) == [{"work_id": "w1", "cause": "engine gone"}]
    assert await _engine_gone_errors(world, session_id) == [{"code": "engine_gone", "message": TAKEN_OVER_GONE}]
    assert await _open_work(session_id) == {}
    assert await world.state(session_id) == "idle"
    assert _after_attach(world, "shutdown") == 1
    assert _after_attach(world, "start") == 0


async def test_attach_s_own_gone_with_nothing_open_writes_nothing(world: SessionWorld) -> None:
    session_id = await world.opened_with_a_turn()
    _attach_answering(world, "gone")
    await _taken_over(world, session_id)
    await world.released(session_id)
    assert await _engine_gone_errors(world, session_id) == []
    assert await _losses(world, session_id) == []
    assert _after_attach(world, "shutdown") == 0


async def test_attach_s_own_gone_over_the_open_turn_ends_it_worker_lost_and_brings_the_engine_down(
    world: SessionWorld,
) -> None:
    session_id, _, task = await turn_held_open(world, "hello")
    await holder_lost(session_id)
    world.kind.hold_turn.set()
    await hold_ended(task)
    _attach_answering(world, "gone")
    taken = await taken_by_the_next_holder(session_id)
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert (ended.data["stopped"], ended.data["cause"]) == (True, "worker lost")
    await world.released(session_id)
    assert await world.state(session_id) == "idle"
    assert await _engine_gone_errors(world, session_id) == []
    assert await _losses(world, session_id) == []
    assert taken.held.engine_up is False
    assert _after_attach(world, "start") == 0
    assert _after_attach(world, "shutdown") == 1


async def test_a_report_during_attach_over_the_open_turn_is_read_as_gone_with_the_kind_s_message(
    world: SessionWorld,
) -> None:
    session_id = await _work_left_open(world, keep_running=True)
    await world.turn_held(session_id, "deploy", turn=2)
    _attach_answering(world, "mid_turn", "process exited")
    await _taken_over(world, session_id)
    await poll_until(lambda: _after_attach(world, "start") == 1)
    (lost,) = [event for event in await world.events_named(session_id, "turn.ended") if event.turn == 2]
    assert (lost.data["stopped"], lost.data["cause"]) == (True, "worker lost")
    assert await _losses(world, session_id) == [{"work_id": "w1", "cause": "engine gone"}]
    assert await _engine_gone_errors(world, session_id) == [{"code": "engine_gone", "message": "process exited"}]
    assert await _open_work(session_id) == {}
    assert await world.state(session_id) == "idle"


async def test_a_report_during_attach_with_nothing_open_writes_the_kind_s_message_once(world: SessionWorld) -> None:
    session_id = await world.opened_with_a_turn()
    _attach_answering(world, "idle", "process exited", "transport refused")
    await _taken_over(world, session_id)
    await world.released(session_id)
    assert await _engine_gone_errors(world, session_id) == [{"code": "engine_gone", "message": "process exited"}]
    assert await _losses(world, session_id) == []
    assert _after_attach(world, "start") == 0
    assert _after_attach(world, "shutdown") == 1


def _attach_reporting_after_it_returns(world: SessionWorld, answer: EngineState) -> None:
    """Have the kind's ``attach`` schedule its report of its engine's end as a task that runs once ``attach`` returned,
    then answer ``answer``."""

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        world.kind.calls.append("attach")
        world.kind.listeners.append(asyncio.create_task(rt.engine_gone(GONE)))
        return answer

    world.kind.attach = attach  # type: ignore[method-assign]


def _the_end_write(events: list[LoggedEvent], turn: int) -> list[LoggedEvent]:
    """The events of turn ``turn``'s ``turn.ended`` write: those logged at that write's transaction time."""
    at = next(event.at for event in events if event.event == "turn.ended" and event.turn == turn)
    return [event for event in events if event.at == at]


async def _input_turn_left_by_a_lost_holder(world: SessionWorld, **body: object) -> str:
    """A session opened with ``body`` whose first turn left the work ``w1`` open and whose holder was lost with its
    input turn 2 running."""
    session_id = await _work_left_open(world, **body)
    await world.turn_held(session_id, "deploy", turn=2)
    _, task = _HOLDERS[session_id]
    await holder_lost(session_id)
    world.kind.hold_turn.set()
    await hold_ended(task)
    return session_id


async def _reports_settled(world: SessionWorld) -> None:
    await poll_until(lambda: all(listener.done() for listener in world.kind.listeners))


async def test_a_report_after_attach_answers_mid_turn_over_an_input_turn_ends_it_engine_gone_with_the_loss(
    world: SessionWorld,
) -> None:
    session_id = await _input_turn_left_by_a_lost_holder(world)
    _attach_reporting_after_it_returns(world, "mid_turn")
    await taken_by_the_next_holder(session_id)
    await world.until_event(session_id, "turn.ended", count=2)
    await _reports_settled(world)
    end = _the_end_write(await world.events(session_id), 2)
    assert [event.event for event in end] == ["turn.ended", "background.lost", "error"]
    assert {key: end[0].data.get(key) for key in ("stopped", "cause")} == {"stopped": True, "cause": "engine gone"}
    assert await _losses(world, session_id) == [{"work_id": "w1", "cause": "engine gone"}]
    assert await _engine_gone_errors(world, session_id) == [{"code": "engine_gone", "message": GONE}]
    assert [call for call in world.kind.calls[world.kind.calls.index("attach") :] if call.startswith("turn ")] == []
    await _the_one_rule_decided(world, keep_running=False)
    assert await commands_taken_and_done(session_id, "input") == [(True, True), (True, True)]


@pytest.mark.parametrize("keep_running", [False, True])
async def test_a_report_after_attach_answers_idle_over_an_input_turn_is_written_in_its_worker_lost_end(
    world: SessionWorld, keep_running: bool
) -> None:
    session_id = await _input_turn_left_by_a_lost_holder(world, keep_running=keep_running)
    _attach_reporting_after_it_returns(world, "idle")
    await taken_by_the_next_holder(session_id)
    await world.until_event(session_id, "turn.ended", count=2)
    await _reports_settled(world)
    end = _the_end_write(await world.events(session_id), 2)
    assert [event.event for event in end] == ["turn.ended", "error", "background.lost", "error"]
    assert {key: end[0].data.get(key) for key in ("stopped", "cause")} == {"stopped": True, "cause": "worker lost"}
    assert [event.data["code"] for event in end if event.event == "error"] == ["worker_lost", "engine_gone"]
    assert await _losses(world, session_id) == [{"work_id": "w1", "cause": "engine gone"}]
    assert await _engine_gone_errors(world, session_id) == [{"code": "engine_gone", "message": GONE}]
    assert await _open_work(session_id) == {}
    await _the_one_rule_decided(world, keep_running=keep_running)


async def test_a_report_after_attach_answers_idle_over_an_engine_turn_is_written_in_its_worker_lost_end(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await _work_left_open(world)
    await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")
    await holder_lost(session_id)

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        world.kind.calls.append("attach")
        return "idle"

    world.kind.attach = attach  # type: ignore[method-assign]
    finish = opening._finish_open_turn
    reported: list[bool] = []

    async def reported_then_finished(holder: Any, *args: Any) -> Any:
        reported.append(holder.held.turn is not None and holder.held.engine_up)
        await holder.runtime.engine_gone(GONE)
        return await finish(holder, *args)

    monkeypatch.setattr(opening, "_finish_open_turn", reported_then_finished)

    await taken_by_the_next_holder(session_id)
    await world.until_event(session_id, "turn.ended", count=2)
    await world.released(session_id)

    assert reported == [True]
    end = _the_end_write(await world.events(session_id), 2)
    assert [event.event for event in end] == ["turn.ended", "error", "background.lost", "error"]
    assert {key: end[0].data.get(key) for key in ("stopped", "cause")} == {"stopped": True, "cause": "worker lost"}
    assert await _losses(world, session_id) == [{"work_id": "w1", "cause": "engine gone"}]
    assert await _engine_gone_errors(world, session_id) == [{"code": "engine_gone", "message": GONE}]
    assert await _open_work(session_id) == {}
    await _the_one_rule_decided(world, keep_running=False)


async def test_a_report_after_attach_answers_mid_turn_over_an_engine_turn_is_written_in_the_kind_s_end_of_it(
    world: SessionWorld,
) -> None:
    session_id = await _work_left_open(world)
    await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")
    await holder_lost(session_id)
    taken_up: asyncio.Future[TurnRuntime] = asyncio.get_running_loop().create_future()

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        world.kind.calls.append("attach")
        taken_up.set_result(await rt.open_turn(ENGINE_ORIGIN, "fe1"))
        world.kind.listeners.append(asyncio.create_task(rt.engine_gone(GONE)))
        return "mid_turn"

    world.kind.attach = attach  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    turn = await taken_up
    await _reports_settled(world)
    await world.until_kind_called("interrupt")
    assert [event.turn for event in await world.events_named(session_id, "turn.ended")] == [1]
    await turn.end()
    end = _the_end_write(await world.events(session_id), 2)
    assert [event.event for event in end] == ["turn.ended", "background.lost", "error"]
    assert {key: end[0].data.get(key) for key in ("stopped", "cause")} == {"stopped": True, "cause": "engine gone"}
    assert await _losses(world, session_id) == [{"work_id": "w1", "cause": "engine gone"}]
    assert await _engine_gone_errors(world, session_id) == [{"code": "engine_gone", "message": GONE}]
    assert await _open_work(session_id) == {}
    await _the_one_rule_decided(world, keep_running=False)


async def test_an_engine_turn_held_over_a_compute_found_asleep_ends_worker_lost_and_closes_the_work_with_no_kind_call(
    world: SessionWorld,
) -> None:
    session_id = await _work_left_open(world, keep_running=True)
    await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")
    await holder_lost(session_id)
    lost_at = len(world.kind.calls)
    record = await read_record(session_id)
    assert record is not None
    assert record.sandbox_session_id is not None
    await world.sandbox.sleep_session(record.sandbox_session_id)
    await taken_by_the_next_holder(session_id)
    await until_commands_done(world, session_id, "engine_turn")
    await world.released(session_id)

    events = await world.events(session_id)
    ended_at = next(i for i, event in enumerate(events) if event.event == "turn.ended" and event.turn == 2)
    after = events[ended_at:]
    assert [event.event for event in after] == ["turn.ended", "error", "background.lost", "error"]
    assert {key: after[0].data.get(key) for key in ("stopped", "cause")} == {"stopped": True, "cause": "worker lost"}
    assert [event.data["code"] for event in after if event.event == "error"] == ["worker_lost", "engine_gone"]
    assert await _losses(world, session_id) == [{"work_id": "w1", "cause": "engine gone"}]
    assert await _engine_gone_errors(world, session_id) == [{"code": "engine_gone", "message": TAKEN_OVER_GONE}]
    assert await _open_work(session_id) == {}
    assert await world.state(session_id) == "idle"
    assert [call for call in world.kind.calls[lost_at:] if call.split()[0] in {"attach", "start", "shutdown"}] == []
    assert await compute_state(record.sandbox_session_id) == "asleep"
