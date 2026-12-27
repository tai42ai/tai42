"""The standalone beat is a member of the fleet: it hears a change, is restarted for one, and stops as it is asked.

``tai backend beat`` runs its engine's scheduler loop on a thread of its own, so the process holds a
census row, takes a reload and a recycle like a worker, and ends at its scheduler's next pass.
"""

from __future__ import annotations

import os
import signal
from collections.abc import Callable
from functools import partial

import pytest
import redis
from tai42_kit.backend import DRAIN_MARGIN_SECONDS

from tai42_e2e import wait_for_async
from tai42_e2e.manifests import build_schedule_recycle_stack, build_schedule_stack
from tai42_e2e.stack import TaiStack
from tai42_e2e.variants import BusWorker
from tai42_e2e.worker_lives import census_lives

pytestmark = [
    pytest.mark.needs(
        "kind:backend",
        "probe-tools",
        "mutable",
        "store:redis",
        "process",
        "setting:extension:schedule_task",
        "setting:backend-scheduler-process",
    ),
    pytest.mark.variants(backend=("celery", "rq"), reason="arq runs no beat process: its worker schedules"),
]

_BEAT = "backend-beat"
_INTERVAL_SECONDS = 2


async def _ready_row_of(stack: TaiStack, process: str) -> BusWorker:
    """The census row of the harness process ``process``, found by its pid, once it reads ``ready``.

    A process writes its row ``resyncing`` before its first resync, so a row read earlier says nothing yet.
    """

    async def ready() -> BusWorker | None:
        rows = [worker for worker in stack.census() if worker.pid == stack.process(process).pid]
        return next((row for row in rows if row.state == "ready"), None)

    return await wait_for_async(ready, deadline=60.0, message=lambda: f"{process} never read ready: {stack.census()}")


async def _wait_fires(stack: TaiStack, key: str, more_than: int, message: str) -> None:
    async def fired() -> bool:
        return len(stack.records(key)) > more_than

    await wait_for_async(fired, deadline=60.0, message=message)


async def _schedule(stack: TaiStack, key: str, name: str) -> None:
    """A schedule whose every fire records ``key`` from the worker that runs it."""
    await stack.api().post(
        "/api/schedules",
        json={
            "target_kind": "tool",
            "target_name": "e2e_record",
            "tool_kwargs": {"key": key, "value": "tick"},
            "cadence": {"kind": "interval", "every": _INTERVAL_SECONDS},
            "schedule_name": name,
        },
    )


@pytest.mark.timeout(480)
@pytest.mark.needs(
    "topology:supervised",
    "setting:TAI_TOOL_RUNS_SHUTDOWN_DRAIN_SECONDS=90",
    "setting:TAI_BUS_APPLY_TIMEOUT=330",
)
async def test_a_queue_name_change_restarts_the_beat_and_its_fires_land_on_the_new_queue(
    fresh_stack: Callable[..., TaiStack], uniq: Callable[[str], str]
) -> None:
    stack = fresh_stack(partial(build_schedule_recycle_stack, queue_name=uniq("before")))
    key = stack.infra.variants.backend.queue_name_env
    beat = await _ready_row_of(stack, _BEAT)
    assert beat.kind == "backend", beat

    record = uniq("beat")
    await _schedule(stack, record, uniq("schedule"))
    await _wait_fires(stack, record, 0, "the schedule never fired on the first queue")

    before = census_lives(stack)
    changed = await stack.api().post("/api/config/env", json={"env": {key: uniq("after")}}, timeout=300.0)

    roll = changed["recycle"]
    assert roll is not None, changed
    assert roll["recycle_stopped"] is None, roll
    # The queue worker this roll restarts first joins with a roll of its own, and either roll may
    # reach the beat first. This one names the beat it restarted under ``recycle``; one it finds
    # restarted already confirms clean and is named under ``skipped``, its new life under ``fresh``.
    rows = [(row["status"], row["keys"]) for row in roll["recycle"] if row["name"] == beat.name]
    if beat.name in roll["skipped"]:
        assert rows == [], roll
        fresh = {life["name"]: life["generation"] for life in roll["fresh"]}
        assert fresh.get(beat.name, 0) > beat.generation, (roll, beat)
    else:
        assert rows == [("recycled", [key])], roll
    assert changed["awaiting_respawn"] == [], changed
    for name, (_kind, generation) in before.items():
        stack.wait_generation_bump(name, generation, deadline=150.0)

    # No worker serves the first queue any more, so a fire that runs now landed on the new one.
    ran = len(stack.records(record))
    await _wait_fires(stack, record, ran + 1, "no fire of the schedule ran on the new queue")


@pytest.mark.timeout(240)
async def test_a_beat_asked_to_stop_ends_at_its_next_pass_and_leaves_no_lock(
    fresh_stack: Callable[..., TaiStack],
) -> None:
    stack = fresh_stack(build_schedule_stack)
    backend = stack.infra.variants.backend
    window, lock = backend.beat_window_seconds(), backend.beat_lock_key(stack.resources)
    assert window is not None
    assert lock is not None
    beat = await _ready_row_of(stack, _BEAT)
    process = stack.process(_BEAT)

    os.kill(process.pid, signal.SIGTERM)

    async def exited() -> bool:
        return not process.is_running()

    await wait_for_async(exited, deadline=window + DRAIN_MARGIN_SECONDS, message="the beat never stopped")
    assert process.poll() == 0, process.log_tail()
    assert beat.name not in {worker.name for worker in stack.census()}, stack.census()
    store = redis.Redis.from_url(stack.resources.redis_url)
    try:
        assert store.exists(lock) == 0
    finally:
        store.close()
