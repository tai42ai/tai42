"""The worker's stop on a REAL Postgres and Redis: each holder told, its hold ended where it reads the queue within
the bound, and past the bound its task ended with the session's queue as it was.

OPT-IN (the harness in ``conftest.py``).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from tai42_contract.agent_kinds import SessionRuntimeRefusedError
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.sessions.actor import engine_turns, turns
from tai42_skeleton.sessions.actor.running_holders import _HOLDERS, held_here, stop_holders

from .conftest import (
    ENGINE_ORIGIN,
    SessionWorld,
    input_pending,
    listener_fails,
    next_holder_executes_the_fail,
    taken_by_the_next_holder,
    worker_stop_lines,
)

pytestmark = pytest.mark.integration


async def _an_input_held_in_its_start(world: SessionWorld) -> tuple[str, asyncio.Task[None], asyncio.Task[Any]]:
    """A released session whose next input's ``kind.start`` waits on ``hold_start``; the holder's task, the send."""
    session_id, sending = await world.input_held_in_its_start("hello")
    return session_id, _HOLDERS[session_id][1], sending


async def test_a_stop_during_the_kind_s_start_ends_the_hold_at_the_start_s_exit_within_the_bound(
    world: SessionWorld, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    session_id, task, sending = await _an_input_held_in_its_start(world)
    stopping = asyncio.create_task(stop_holders())
    await asyncio.sleep(0.2)
    assert not stopping.done()
    world.kind.hold_start.set()
    await asyncio.wait_for(stopping, WAIT_TIMEOUT_S)
    # A stop that did not end the hold at the start's exit would end it at its bound, cancelling the task.
    assert not task.cancelled()
    assert task.exception() is None
    assert worker_stop_lines(caplog, session_id) == [
        (logging.INFO, f"session {session_id}: its worker stops; the hold ends and its lease lapses")
    ]
    names = await world.event_names(session_id)
    assert "turn.started" not in names
    assert "input.dropped" not in names
    assert "place" not in world.kind.calls
    assert await input_pending(session_id)
    sent = await asyncio.wait_for(sending, WAIT_TIMEOUT_S)
    assert sent["turn"] is None
    await taken_by_the_next_holder(session_id)
    (started,) = await world.until_event(session_id, "turn.started")
    assert started.turn == 1
    await world.until_event(session_id, "turn.ended")


async def test_a_stop_past_the_bound_ends_the_holder_s_task_and_its_pending_fail_survives_for_the_next_holder(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    caplog.set_level(logging.INFO)
    session_id, task, sending = await _an_input_held_in_its_start(world)
    await listener_fails(world)
    loop = asyncio.get_running_loop()
    began = loop.time()
    await asyncio.wait_for(stop_holders(), WAIT_TIMEOUT_S)
    assert loop.time() - began >= 0.5
    assert task.cancelled()
    assert worker_stop_lines(caplog, session_id) == [
        (
            logging.WARNING,
            f"session {session_id}: its holder still held past TAI_SESSIONS_STOP_SECONDS (0.5); its task is ended",
        )
    ]
    assert await input_pending(session_id)
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)
    world.kind.hold_start.set()
    await next_holder_executes_the_fail(world, session_id)
    await world.until_event(session_id, "turn.ended")
    names = await world.event_names(session_id)
    assert names.index("session.failed") < names.index("turn.started")


def _stopped_where_the_reach_is_computed(monkeypatch: pytest.MonkeyPatch, module: Any, session_id: str) -> None:
    """The worker's stop told to the session's holder as ``module`` first computes a turn's tool reach: after the last
    kind call, before the write that would start the turn. Every later computation runs as it is."""
    compute = module.compute_tool_reach
    told: list[str] = []

    async def compute_once_stopped(*args: Any) -> Any:
        if not told:
            holder = held_here(session_id)
            assert holder is not None
            holder.stop()
            told.append(session_id)
        return await compute(*args)

    monkeypatch.setattr(module, "compute_tool_reach", compute_once_stopped)


async def test_a_stop_told_before_an_input_s_turn_starts_ends_the_hold_before_its_write_and_the_next_holder_runs_it(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    session_id = await world.opened()
    await world.released(session_id)
    _stopped_where_the_reach_is_computed(monkeypatch, turns, session_id)
    sent = await world.send(session_id, "hello")
    assert sent["turn"] is None
    assert held_here(session_id) is None
    assert worker_stop_lines(caplog, session_id) == [
        (logging.INFO, f"session {session_id}: its worker stops; the hold ends and its lease lapses")
    ]
    assert "turn.started" not in await world.event_names(session_id)
    assert await input_pending(session_id)
    await taken_by_the_next_holder(session_id)
    (started,) = await world.until_event(session_id, "turn.started")
    assert started.turn == 1


async def test_a_stop_told_before_an_engine_turn_starts_refuses_the_waiting_call_as_lost_with_its_worker(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    session_id = await world.opened(keep_running=True)
    runtime = world.runtime
    _stopped_where_the_reach_is_computed(monkeypatch, engine_turns, session_id)
    with pytest.raises(SessionRuntimeRefusedError, match=r"^engine turn fe1 was lost with its worker$"):
        await runtime.open_turn(ENGINE_ORIGIN, "fe1")
    assert worker_stop_lines(caplog, session_id) == [
        (logging.INFO, f"session {session_id}: its worker stops; the hold ends and its lease lapses")
    ]
    assert "turn.started" not in await world.event_names(session_id)
