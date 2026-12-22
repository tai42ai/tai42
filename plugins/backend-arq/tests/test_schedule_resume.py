"""Resuming an arq schedule: a run that came while it was paused is not made up, one still to come is kept."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
from arq.constants import job_key_prefix
from tai42_contract.backend import CrontabCadence, IntervalCadence, ScheduleRecord

from tai42_backend_arq import schedule_store, scheduler
from tai42_backend_arq.schedule_store import ArqScheduleStore

from .conftest import SCHEDULE_OWNERSHIP, SETTINGS_QUEUE, built_worker, unlocked_schedule

_NAME = "nightly"


async def _stored(cadence: IntervalCadence | CrontabCadence, *, paused: bool, next_run_in: float) -> ArqScheduleStore:
    """A store holding one schedule whose next run is ``next_run_in`` seconds from now."""
    store = ArqScheduleStore()
    await store.write(
        ScheduleRecord(
            name=_NAME,
            target_kind="tool",
            target_name="echo",
            cadence=cadence,
            paused=paused,
            ownership=SCHEDULE_OWNERSHIP,
        )
    )
    assert await store.update(_NAME, cadence=None, next_run_at_ts=time.time() + next_run_in)
    return store


async def _pending(redis: Any) -> str:
    """The id of the job the schedule waits on."""
    return (await redis.hget(f"arq:schedule:{_NAME}", "job_id")).decode()


@pytest.mark.parametrize(
    ("cadence", "overdue", "ahead"),
    [
        (IntervalCadence(every=3600), 10, (3590, 3600)),
        (IntervalCadence(every=10), 45, (5, 10)),
        (CrontabCadence(), 90, (0, 60)),
    ],
    ids=["hourly", "every-ten-seconds", "every-minute-crontab"],
)
async def test_a_resume_moves_a_run_that_came_while_paused_to_the_cadence_s_next_time(
    arq_redis: Any, cadence: IntervalCadence | CrontabCadence, overdue: float, ahead: tuple[float, float]
) -> None:
    store = await _stored(cadence, paused=True, next_run_in=-overdue)

    assert await store.set_paused(_NAME, False) is True

    stored = await store.read(_NAME)
    assert stored is not None
    assert stored.paused is False
    assert stored.next_run_at_ts is not None
    assert ahead[0] < stored.next_run_at_ts - time.time() <= ahead[1]
    due_ms = await arq_redis.zscore(SETTINGS_QUEUE, await _pending(arq_redis))
    assert due_ms / 1000 == pytest.approx(stored.next_run_at_ts, abs=1)


async def test_a_resume_keeps_a_set_next_run_still_ahead(arq_redis: Any) -> None:
    store = await _stored(IntervalCadence(every=3600), paused=True, next_run_in=100)
    before, pending = await store.read(_NAME), await _pending(arq_redis)
    assert before is not None

    assert await store.set_paused(_NAME, False) is True

    assert await store.read(_NAME) == before.model_copy(update={"paused": False})
    assert await _pending(arq_redis) == pending


async def test_a_resume_of_an_overdue_schedule_that_is_not_paused_moves_nothing(arq_redis: Any) -> None:
    store = await _stored(IntervalCadence(every=3600), paused=False, next_run_in=-10)
    before, pending = await store.read(_NAME), await _pending(arq_redis)

    assert await store.set_paused(_NAME, False) is True

    assert await store.read(_NAME) == before
    assert await _pending(arq_redis) == pending


# arq's own ``Worker.close`` closes its pool through redis-py's deprecated ``close``.
@pytest.mark.filterwarnings("ignore:Call to deprecated close:DeprecationWarning")
@pytest.mark.parametrize("definition_expired", [False, True], ids=["job-kept", "job-s-definition-expired"])
async def test_a_schedule_overdue_when_resumed_runs_on_its_cadence_and_makes_up_no_run(
    stub_app: Any, queue: Any, bind_pool: Any, monkeypatch: pytest.MonkeyPatch, definition_expired: bool
) -> None:
    bind_pool(queue)
    monkeypatch.setattr(scheduler, "schedule_lock", unlocked_schedule)
    monkeypatch.setattr(schedule_store, "schedule_lock", unlocked_schedule)
    fired: list[float] = []
    twice = asyncio.Event()

    async def body(key: str, arguments: dict[str, Any]) -> None:
        fired.append(time.time())
        if len(fired) == 2:
            twice.set()

    stub_app.tools.reply.side_effect = body
    store = await _stored(IntervalCadence(every=1), paused=True, next_run_in=-45)
    dropped = await _pending(queue)
    if definition_expired:
        await queue.delete(job_key_prefix + dropped)

    async with built_worker("--poll-delay", "0.05") as runtime:
        if definition_expired:
            run = asyncio.ensure_future(runtime.run_on_loop())
            # The worker drops a job whose definition is gone.
            async with asyncio.timeout(5):
                while await queue.zscore(SETTINGS_QUEUE, dropped) is not None:
                    await asyncio.sleep(0.05)
            resumed_at = await _resumed(store)
        else:
            resumed_at = await _resumed(store)
            run = asyncio.ensure_future(runtime.run_on_loop())
        await asyncio.wait_for(twice.wait(), 10)
        runtime.request_drain()
        with pytest.raises(asyncio.CancelledError):
            await run

    assert fired[0] >= resumed_at + 1
    assert fired[1] - fired[0] > 0.5


async def _resumed(store: ArqScheduleStore) -> float:
    """Resume the schedule; the time it was asked."""
    asked_at = time.time()
    assert await store.set_paused(_NAME, False) is True
    return asked_at
