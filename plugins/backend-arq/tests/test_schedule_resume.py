"""Resuming an arq schedule: a run that came while it was paused is not made up, one still to come is kept."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
from arq.constants import abort_jobs_ss, in_progress_key_prefix, job_key_prefix
from redis import ConnectionError as RedisConnectionError
from redis.asyncio.client import Pipeline
from tai42_contract.backend import CrontabCadence, IntervalCadence, ScheduleRecord
from tai42_kit.utils.schedule_subject import SCHEDULE_RETRY_ARG

from tai42_backend_arq import schedule_store, scheduler
from tai42_backend_arq.schedule_store import ArqScheduleStore
from tai42_backend_arq.settings import arq_settings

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
            kwargs={SCHEDULE_RETRY_ARG: "never_reached"},
            cadence=cadence,
            paused=paused,
            ownership=SCHEDULE_OWNERSHIP,
        )
    )
    assert await store.update(_NAME, cadence=None, next_run_at_ts=time.time() + next_run_in)
    return store


async def _pending(redis: Any) -> str:
    """The id of the job the schedule waits on."""
    return (await redis.hget(arq_settings().arq_schedule_key(_NAME), "job_id")).decode()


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
    replaced = await _pending(arq_redis)

    assert await store.set_paused(_NAME, False) is True

    stored = await store.read(_NAME)
    assert stored is not None
    assert stored.paused is False
    assert stored.next_run_at_ts is not None
    assert ahead[0] < stored.next_run_at_ts - time.time() <= ahead[1]
    assert await arq_redis.zscore(abort_jobs_ss, replaced) is not None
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


async def test_a_resume_while_the_schedule_s_own_run_executes_keeps_its_job(arq_redis: Any) -> None:
    store = await _stored(IntervalCadence(every=3600), paused=True, next_run_in=-10)
    pending = await _pending(arq_redis)
    await arq_redis.set(in_progress_key_prefix + pending, b"1")
    before = await store.read(_NAME)
    assert before is not None

    assert await store.set_paused(_NAME, False) is True

    assert await store.read(_NAME) == before.model_copy(update={"paused": False})
    assert await _pending(arq_redis) == pending


@pytest.mark.filterwarnings("ignore:Call to deprecated close:DeprecationWarning")
async def test_a_schedule_paused_and_resumed_during_its_run_keeps_its_times_and_overlaps_no_run(
    stub_app: Any, queue: Any, bind_pool: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    bind_pool(queue)
    monkeypatch.setattr(scheduler, "schedule_lock", unlocked_schedule)
    monkeypatch.setattr(schedule_store, "schedule_lock", unlocked_schedule)
    runs: list[list[float]] = []
    started, twice = asyncio.Event(), asyncio.Event()

    async def body(key: str, arguments: dict[str, Any]) -> None:
        run = [time.time()]
        runs.append(run)
        started.set()
        if len(runs) == 2:
            twice.set()
        await asyncio.sleep(1.5)
        run.append(time.time())

    stub_app.tools.reply.side_effect = body
    store = await _stored(IntervalCadence(every=3), paused=False, next_run_in=0.2)
    listed = await store.read(_NAME)
    assert listed is not None
    assert listed.next_run_at_ts is not None

    async with built_worker("--poll-delay", "0.05") as runtime:
        run = asyncio.ensure_future(runtime.run_on_loop())
        await asyncio.wait_for(started.wait(), 10)
        await asyncio.sleep(0.5)
        assert await store.set_paused(_NAME, True) is True
        assert await store.set_paused(_NAME, False) is True
        await asyncio.wait_for(twice.wait(), 10)
        runtime.request_drain()
        with pytest.raises(asyncio.CancelledError):
            await run

    assert runs[1][0] >= runs[0][1]
    assert runs[1][0] == pytest.approx(listed.next_run_at_ts + 3, abs=0.8)


def _drop_the_next_enqueue(monkeypatch: pytest.MonkeyPatch) -> None:
    """Break the connection in the next transaction that queues a job, before the server applies it."""
    execute, left = Pipeline._execute_transaction, [True]

    async def dropped(self: Any, connection: Any, commands: Any, raise_on_error: bool) -> Any:
        if left and any(command[0][0] == "PSETEX" for command in commands):
            left.clear()
            raise RedisConnectionError("the connection dropped")
        return await execute(self, connection, commands, raise_on_error)

    monkeypatch.setattr(Pipeline, "_execute_transaction", dropped)


async def _queued_in(redis: Any) -> float:
    """The seconds until the job the schedule waits on is due in the queue."""
    due_ms = await redis.zscore(SETTINGS_QUEUE, await _pending(redis))
    assert due_ms is not None
    return due_ms / 1000 - time.time()


async def test_a_resume_asked_again_after_its_enqueue_failed_queues_the_next_run(
    arq_redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = await _stored(IntervalCadence(every=3600), paused=True, next_run_in=-10)
    _drop_the_next_enqueue(monkeypatch)
    with pytest.raises(RuntimeError, match="arq did not confirm that the next run of schedule"):
        await store.set_paused(_NAME, False)

    assert await store.set_paused(_NAME, False) is True

    assert await _queued_in(arq_redis) == pytest.approx(3600, abs=5)


@pytest.mark.parametrize("paused", [True, False], ids=["paused", "running"])
@pytest.mark.parametrize(("next_run_in", "queued_in"), [(100, 100), (-10, 3600)], ids=["ahead", "passed"])
async def test_a_resume_of_a_schedule_whose_job_was_lost_queues_its_next_run(
    arq_redis: Any, monkeypatch: pytest.MonkeyPatch, paused: bool, next_run_in: float, queued_in: float
) -> None:
    store = await _stored(IntervalCadence(every=3600), paused=paused, next_run_in=50)
    _drop_the_next_enqueue(monkeypatch)
    with pytest.raises(RuntimeError, match="arq did not confirm that the next run of schedule"):
        await store.update(_NAME, cadence=None, next_run_at_ts=time.time() + next_run_in)

    assert await store.set_paused(_NAME, False) is True

    stored = await store.read(_NAME)
    assert stored is not None
    assert stored.next_run_at_ts is not None
    assert stored.paused is False
    assert stored.next_run_at_ts - time.time() == pytest.approx(queued_in, abs=5)
    assert await _queued_in(arq_redis) == pytest.approx(queued_in, abs=5)


async def test_a_resume_waits_for_the_schedule_s_lock(arq_redis: Any) -> None:
    store = await _stored(IntervalCadence(every=3600), paused=True, next_run_in=-10)
    async with scheduler.schedule_lock(arq_redis, _NAME):
        resume = asyncio.ensure_future(store.set_paused(_NAME, False))
        await asyncio.sleep(0.3)
        assert not resume.done()
        assert (await arq_redis.hget(arq_settings().arq_schedule_key(_NAME), "paused")) == b"true"
    assert await resume is True


async def test_a_next_run_days_past_is_queued_at_once(arq_redis: Any) -> None:
    await _stored(IntervalCadence(every=3600), paused=False, next_run_in=-3 * 86400)
    assert await _queued_in(arq_redis) == pytest.approx(0, abs=5)


@pytest.mark.parametrize("act", ["resume", "update", "write"])
async def test_an_act_that_queues_a_lost_schedule_s_next_run_clears_its_recovery_error(
    arq_redis: Any, monkeypatch: pytest.MonkeyPatch, act: str
) -> None:
    store = await _stored(IntervalCadence(every=3600), paused=False, next_run_in=50)
    await arq_redis.delete(job_key_prefix + await _pending(arq_redis))
    _drop_the_next_enqueue(monkeypatch)
    await scheduler.recover_stalled_schedules({"redis": arq_redis})
    failed = await store.read(_NAME)
    assert failed is not None
    assert failed.error is not None

    if act == "resume":
        assert await store.set_paused(_NAME, False) is True
    elif act == "update":
        assert await store.update(_NAME, cadence=None, next_run_at_ts=time.time() + 100) is True
    else:
        await _stored(IntervalCadence(every=3600), paused=False, next_run_in=50)

    healed = await store.read(_NAME)
    assert healed is not None
    assert healed.error is None
    assert await _queued_in(arq_redis) > 0
