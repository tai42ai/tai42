"""A take-over that finds the engine gone, on a REAL Postgres and Redis: ``attach``'s own ``gone`` and the kind's report
of its engine's end during ``attach``, read as ``gone`` whatever the member returns, each closing the open work as lost
with the session's one ``error``; then the one rule: the engine brought up again with ``keep_running``, else
``kind.shutdown`` called where an end was written.

OPT-IN (the harness in ``conftest.py``).
"""

from __future__ import annotations

import pytest
from tai42_contract.agent_kinds import Acknowledged, EngineState, SessionRuntime
from tai42_kit.time_testing import poll_until

from tai42_skeleton.sessions.store import read_record

from .conftest import SessionWorld, hold_ended, holder_lost, taken_by_the_next_holder, turn_held_open

pytestmark = pytest.mark.integration

#: The ``error``'s message of a take-over whose ``attach`` answered ``gone`` of itself with work open.
TAKEN_OVER_GONE = "the engine was gone when the session was taken over; its open work is lost"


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
