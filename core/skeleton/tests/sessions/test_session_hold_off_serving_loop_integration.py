"""A sender off the serving loop on a REAL Postgres and Redis: a job's own loop, which ends with the job, takes no hold
and serves no holder, nor answers one this worker runs; the command it wrote waits, and the walk takes the session and
runs it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from contextlib import closing
from typing import Any

import pytest
from tai42_kit.backend import PrivateLoop

from tai42_skeleton.sessions.actor.running_holders import held_here
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.store import read_record

from .conftest import SessionWorld, turn_held_open, walked

pytestmark = pytest.mark.integration


async def _on_a_job_loop[R](work: Coroutine[Any, Any, R]) -> R:
    """Run ``work`` as a backend job runs its coroutine: on a loop of its own, on its own thread, closed after it."""

    def job() -> R:
        with closing(PrivateLoop()) as private:
            return private.run(work)

    return await asyncio.to_thread(job)


async def test_a_hold_tried_off_the_serving_loop_takes_no_lease_and_serves_no_holder(world: SessionWorld) -> None:
    session_id = await world.opened()
    await world.released(session_id)

    assert await _on_a_job_loop(hold_and_serve(session_id)) is None

    record = await read_record(session_id)
    assert record is not None
    assert (record.holder, record.lease_until) == (None, None)
    assert held_here(session_id) is None


async def test_a_hold_tried_off_the_serving_loop_leaves_the_holder_this_worker_runs_unanswered(
    world: SessionWorld,
) -> None:
    session_id, holder, task = await turn_held_open(world, "held")

    assert await _on_a_job_loop(hold_and_serve(session_id)) is None

    assert held_here(session_id) is holder
    assert not task.done()


async def test_an_input_a_job_writes_waits_for_the_walk_which_takes_the_session_and_runs_its_turn(
    world: SessionWorld,
) -> None:
    session_id = await world.opened()
    await world.released(session_id)

    answer = await _on_a_job_loop(world.send(session_id, "from a job"))

    assert answer["turn"] is None
    names = await world.event_names(session_id)
    assert "input.queued" in names
    assert "turn.started" not in names
    await walked(session_id)
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.turn == 1
