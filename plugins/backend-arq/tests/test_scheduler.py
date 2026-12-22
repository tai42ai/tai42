"""Scheduler behavior: transitions, abort semantics, the self-rescheduling
``task_scheduler``, and the startup watchdog."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import orjson
import pytest
from arq.constants import job_key_prefix
from arq.jobs import JobStatus
from tai42_contract.backend import IntervalCadence, ScheduleRecord

from tai42_backend_arq import scheduler
from tai42_backend_arq.records import ScheduleStoreFormatError
from tai42_backend_arq.schedule_store import ArqScheduleStore
from tai42_backend_arq.settings import TaskFailedError

from .conftest import (
    SCHEDULE_OWNERSHIP,
    SCHEDULE_OWNERSHIP_JSON,
    SETTINGS_QUEUE,
    DeleteOnLockRedis,
    HangingJob,
    backend_tools,
    handle_of,
)


def _job_type(**results: Any) -> type:
    """A fake ``Job`` class whose per-instance behavior is keyed by job id.

    A list status value is consumed one entry per call; the last entry repeats.
    """

    class _Job:
        def __init__(self, job_id: str, *args: Any, **kwargs: Any) -> None:
            self.job_id = job_id

        async def status(self) -> JobStatus:
            value = results.get(f"status:{self.job_id}", JobStatus.deferred)
            if isinstance(value, list):
                value = value.pop(0) if len(value) > 1 else value[0]
            if isinstance(value, Exception):
                raise value
            return value

        async def abort(self, *, timeout: float | None = None, poll_delay: float = 0.5) -> bool:
            value = results.get(f"abort:{self.job_id}", True)
            if isinstance(value, Exception):
                raise value
            return value

    return _Job


def _seed(redis: Any, name: str, *, definition: bool = True, **overrides: bytes) -> str:
    """Seed the hash of ``name``; with ``definition`` the run it names has its arq job definition."""
    key = f"arq:schedule:{name}"
    mapping: dict[bytes, bytes] = {
        b"target": b"tool_execution",
        b"args": orjson.dumps(["a"]),
        b"kwargs": orjson.dumps({"backend_tool_name": "t", "backend_schedule_target_kind": "tool"}),
        b"schedule": orjson.dumps({"kind": "interval", "every": 60.0, "relative": False}),
        b"cron_or_interval": b"60",
        b"paused": b"false",
        b"ownership": SCHEDULE_OWNERSHIP_JSON.encode(),
        b"job_id": b"pending-1",
        b"last_scheduled_ts": str(datetime.now(UTC).timestamp()).encode(),
        b"aborted": b"",
    }
    mapping.update({field.encode(): value for field, value in overrides.items()})
    redis._store[key] = mapping
    if definition and mapping[b"job_id"]:
        redis._kv[job_key_prefix + mapping[b"job_id"].decode()] = "definition"
    return key


# -- wait_job_result ---------------------------------------------------------------


async def test_wait_job_result_returns_result() -> None:
    class _Job:
        async def result(self, timeout: float | None = None) -> Any:
            return {"ok": True}

    assert await scheduler.wait_job_result(_Job()) == {"ok": True}  # type: ignore[arg-type]


async def test_wait_job_result_converts_replayed_abort_to_failure() -> None:
    """A stored abort replays out of ``Job.result`` as its revived
    ``CancelledError``; it re-raises as ``TaskFailedError`` carrying the stored
    detail so it can never read as a cancellation of the calling task."""

    class _Job:
        async def result(self, timeout: float | None = None) -> Any:
            raise asyncio.CancelledError("CancelledError()")

    with pytest.raises(TaskFailedError, match=r"CancelledError\(\)") as excinfo:
        await scheduler.wait_job_result(_Job())  # type: ignore[arg-type]
    assert excinfo.value.error_type == "CancelledError"
    assert isinstance(excinfo.value.__cause__, asyncio.CancelledError)


async def test_wait_job_result_reraises_own_cancellation() -> None:
    """A cancellation of the task CALLING ``wait_job_result`` surfaces from the
    same ``await`` as a replayed stored abort. It must propagate as the
    cancellation it is, never convert into a ``TaskFailedError``."""
    job = HangingJob()
    task = asyncio.get_running_loop().create_task(scheduler.wait_job_result(job))  # type: ignore[arg-type]
    await job.entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# -- request_job_abort ---------------------------------------------------------------


async def test_abort_job_reraises_own_cancellation() -> None:
    """arq's ``Job.abort`` catches a CancelledError raised while it polls the
    result key and returns ``True`` -- including a cancellation of the task
    CALLING it. ``abort_job`` re-raises that swallowed cancellation instead of
    handing back a false confirmed-abort verdict."""
    entered = asyncio.Event()

    class _SwallowingJob:
        async def abort(self, *, timeout: float | None = None, poll_delay: float = 0.5) -> bool:
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # Exactly what arq's abort() does with the poll's CancelledError.
                return True
            raise AssertionError("unreachable")

    task = asyncio.get_running_loop().create_task(scheduler.abort_job(_SwallowingJob(), timeout=0))  # type: ignore[arg-type]
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_request_job_abort_confirmed() -> None:
    job = _job_type()("j1")
    assert await scheduler.request_job_abort(job) is True


async def test_request_job_abort_pending_confirmation_returns_false(caplog) -> None:
    job = _job_type(**{"abort:j1": TimeoutError()})("j1")
    with caplog.at_level("INFO", logger="tai42_backend_arq.scheduler"):
        assert await scheduler.request_job_abort(job) is False
    assert any("abort of job j1 requested" in record.getMessage() for record in caplog.records)


async def test_request_job_abort_real_error_propagates() -> None:
    job = _job_type(**{"abort:j1": ConnectionError("redis gone")})("j1")
    with pytest.raises(ConnectionError, match="redis gone"):
        await scheduler.request_job_abort(job)


@pytest.mark.parametrize("status", [JobStatus.complete, JobStatus.not_found])
async def test_request_job_abort_finished_or_missing_job_needs_no_abort(status) -> None:
    """A finished or missing job is guaranteed not to run, so no abort request
    is issued -- ``Job.abort`` on a finished job would replay its stored
    outcome, re-raising a failed job's own exception as an abort failure."""
    job = _job_type(**{"status:j1": status, "abort:j1": RuntimeError("stored outcome must not be replayed")})("j1")
    assert await scheduler.request_job_abort(job) is True


@pytest.mark.parametrize("final_status", [JobStatus.complete, JobStatus.not_found])
async def test_request_job_abort_job_finishing_during_request_reads_as_done(final_status) -> None:
    """``Job.abort`` polls the result key while it waits, so a job finishing on
    its own mid-request replays its stored outcome out of the abort call. The
    job is finished -- guaranteed not to run -- so that replay must translate to
    ``True``, never surface as an abort failure."""
    job = _job_type(
        **{
            "status:j1": [JobStatus.in_progress, final_status],
            "abort:j1": ValueError("the job's own stored failure"),
        }
    )("j1")
    assert await scheduler.request_job_abort(job) is True


@pytest.mark.parametrize("final_status", [JobStatus.complete, JobStatus.not_found])
async def test_request_job_abort_success_replay_reads_as_done(final_status) -> None:
    """A job SUCCEEDING (or vanishing without a retained result) while the
    abort request is in flight makes ``Job.abort`` return a plain ``False``
    instead of raising -- the other replay shape. The job is equally finished
    and guaranteed not to run, so this must also translate to ``True``, never
    read as a still-pending abort request."""
    job = _job_type(**{"status:j1": [JobStatus.in_progress, final_status], "abort:j1": False})("j1")
    assert await scheduler.request_job_abort(job) is True


async def test_request_job_abort_unconfirmed_false_with_live_job_stays_false(caplog) -> None:
    """An abort call reporting ``False`` while the job still reads as live has
    no finished outcome to translate: the request is recorded but unconfirmed,
    reported exactly like the elapsed-wait path."""
    job = _job_type(**{"status:j1": JobStatus.in_progress, "abort:j1": False})("j1")
    with caplog.at_level("INFO", logger="tai42_backend_arq.scheduler"):
        assert await scheduler.request_job_abort(job) is False
    assert any("abort of job j1 requested" in record.getMessage() for record in caplog.records)


# -- safe_schedule_transition -----------------------------------------------------------


async def test_transition_replaces_pending_job_and_writes_mapping(fake_redis, monkeypatch) -> None:
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type()))
    key = _seed(fake_redis, "s1")

    job = await scheduler.safe_schedule_transition(
        fake_redis, "s1", defer_by=60, last_scheduled_ts=123.0, mapping_updates={"paused": "true"}
    )

    stored = fake_redis._store[key]
    assert stored[b"job_id"] == job.job_id.encode()
    assert stored[b"last_scheduled_ts"] == b"123.0"
    assert stored[b"paused"] == b"true"
    # The replacement went through the scheduler function.
    assert fake_redis.enqueued[0][0] == "task_scheduler"


async def test_transition_skipped_when_preempted(fake_redis, monkeypatch) -> None:
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type()))
    key = _seed(fake_redis, "s1", job_id=b"pending-1")

    async def _names_someone_else(current_job_id: str) -> bool:
        return current_job_id == "someone-else"

    result = await scheduler.safe_schedule_transition(
        fake_redis, "s1", defer_by=60, last_scheduled_ts=123.0, proceed_if=_names_someone_else
    )

    assert result is None
    assert fake_redis.enqueued == []
    assert fake_redis._store[key][b"job_id"] == b"pending-1"


async def test_transition_over_finished_pending_job_proceeds(fake_redis, monkeypatch) -> None:
    """Replacing a schedule whose recorded pending job already finished (e.g.
    it failed without rescheduling) must proceed: there is nothing to abort,
    and the old job's stored failure must not resurface as a transition error."""
    monkeypatch.setattr(
        scheduler,
        "job_handle",
        handle_of(
            _job_type(
                **{
                    "status:pending-1": JobStatus.complete,
                    "abort:pending-1": RuntimeError("stored outcome must not be replayed"),
                }
            )
        ),
    )
    key = _seed(fake_redis, "s1")

    job = await scheduler.safe_schedule_transition(fake_redis, "s1", defer_by=60, last_scheduled_ts=123.0)

    assert fake_redis._store[key][b"job_id"] == job.job_id.encode()
    assert fake_redis.enqueued[0][0] == "task_scheduler"


async def test_transition_never_resurrects_deleted_schedule(fake_redis, monkeypatch) -> None:
    """A transition whose mapping is not a full schedule definition (the
    update/recovery paths) that finds the hash gone lost a race with a delete:
    it must skip -- writing anyway would recreate the schedule as a partial
    hash with no target or schedule, unrunnable and unexportable."""
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type()))

    result = await scheduler.safe_schedule_transition(
        fake_redis, "gone", defer_by=60, last_scheduled_ts=123.0, mapping_updates={"paused": "false"}
    )

    assert result is None
    assert fake_redis.enqueued == []
    assert "arq:schedule:gone" not in fake_redis._store


async def test_transition_with_full_definition_creates_missing_schedule(fake_redis, monkeypatch) -> None:
    """The create/import paths carry the full durable definition, so they may
    (and must) write a hash that does not exist yet."""
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type()))
    mapping = {
        "target": "tool_execution",
        "args": orjson.dumps([]),
        "kwargs": orjson.dumps({"backend_tool_name": "t", "backend_schedule_target_kind": "tool"}),
        "schedule": orjson.dumps({"kind": "interval", "every": 60.0, "relative": False}),
        "cron_or_interval": "60",
        "paused": "false",
        "ownership": SCHEDULE_OWNERSHIP_JSON,
    }

    job = await scheduler.safe_schedule_transition(
        fake_redis, "fresh", defer_by=60, last_scheduled_ts=123.0, mapping_updates=mapping
    )

    assert job is not None
    assert fake_redis._store["arq:schedule:fresh"][b"target"] == b"tool_execution"
    assert fake_redis.enqueued[0][0] == "task_scheduler"


async def test_transition_abort_failure_stops_before_enqueue(fake_redis, monkeypatch) -> None:
    monkeypatch.setattr(
        scheduler, "job_handle", handle_of(_job_type(**{"abort:pending-1": RuntimeError("abort failed")}))
    )
    key = _seed(fake_redis, "s1")

    with pytest.raises(RuntimeError, match="abort failed"):
        await scheduler.safe_schedule_transition(fake_redis, "s1", defer_by=60, last_scheduled_ts=123.0)

    assert fake_redis.enqueued == []
    assert fake_redis._store[key][b"job_id"] == b"pending-1"


# -- abort_schedule_task ---------------------------------------------------------------


async def test_abort_schedule_task_marks_and_requests_abort(fake_redis, monkeypatch, bind_pool) -> None:
    bind_pool(fake_redis)
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type()))
    key = _seed(fake_redis, "s1")

    await scheduler.abort_schedule_task(key)

    assert fake_redis._store[key][b"aborted"] == b"pending-1"


async def test_abort_schedule_task_noop_without_job_or_key(fake_redis, monkeypatch, bind_pool) -> None:
    bind_pool(fake_redis)
    monkeypatch.setattr(
        scheduler, "job_handle", handle_of(_job_type(**{"abort:pending-1": RuntimeError("must not be called")}))
    )

    # Missing key: nothing happens.
    await scheduler.abort_schedule_task("arq:schedule:absent")

    # Present key without a pending job id: nothing to abort.
    key = _seed(fake_redis, "s1", job_id=b"")
    await scheduler.abort_schedule_task(key)
    assert fake_redis._store[key][b"aborted"] == b""


async def test_abort_schedule_task_error_propagates(fake_redis, monkeypatch, bind_pool) -> None:
    bind_pool(fake_redis)
    monkeypatch.setattr(
        scheduler, "job_handle", handle_of(_job_type(**{"abort:pending-1": ConnectionError("redis gone")}))
    )
    key = _seed(fake_redis, "s1")

    with pytest.raises(ConnectionError, match="redis gone"):
        await scheduler.abort_schedule_task(key)


# -- task_scheduler ---------------------------------------------------------------------


class _EnqueueRecordingRedis:
    """Extends the fake with target-job results so ``task_scheduler`` can await
    the enqueued target's result."""

    def __init__(self, base: Any, result: Any = "ran") -> None:
        self._base = base
        self._result = result
        self.targets: list[tuple[Any, ...]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> Any:
        if function == "task_scheduler":
            return await self._base.enqueue_job(function, *args, **kwargs)
        self.targets.append((function, args, kwargs))
        result = self._result

        class _TargetJob:
            job_id = "target-1"

            async def result(self, timeout: float | None = None) -> Any:
                if isinstance(result, BaseException):
                    raise result
                return result

        return _TargetJob()


async def test_task_scheduler_runs_target_and_reschedules(fake_redis, monkeypatch) -> None:
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type()))
    key = _seed(fake_redis, "s1")
    redis = _EnqueueRecordingRedis(fake_redis)

    out = await scheduler.task_scheduler({"redis": redis, "job_id": "pending-1", "job_try": 1}, "s1")

    assert out == "ran"
    assert redis.targets == [
        (
            "tool_execution",
            ("a",),
            {"_queue_name": "arq:queue", "backend_tool_name": "t", "backend_schedule_target_kind": "tool"},
        )
    ]
    # Rescheduled: the hash now points at the replacement scheduler job.
    assert fake_redis._store[key][b"job_id"] != b"pending-1"
    assert float(fake_redis._store[key][b"last_scheduled_ts"]) > datetime.now(UTC).timestamp() - 5


async def test_task_scheduler_aborted_target_records_failure_and_reschedules(fake_redis, monkeypatch) -> None:
    """A target aborted mid-run replays its stored abort as a revived
    ``CancelledError``. It surfaces as ``TaskFailedError`` (a raw
    CancelledError would read to the worker as a cancellation of the scheduler
    job and trigger a retry) and the schedule still reschedules itself."""
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type()))
    key = _seed(fake_redis, "s1")
    redis = _EnqueueRecordingRedis(fake_redis, result=asyncio.CancelledError("CancelledError()"))

    with pytest.raises(TaskFailedError, match=r"CancelledError\(\)"):
        await scheduler.task_scheduler({"redis": redis, "job_id": "pending-1", "job_try": 1}, "s1")

    assert fake_redis._store[key][b"job_id"] != b"pending-1"


async def test_task_scheduler_paused_skips_target_but_reschedules(fake_redis, monkeypatch) -> None:
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type()))
    key = _seed(fake_redis, "s1", paused=b"true")
    redis = _EnqueueRecordingRedis(fake_redis)

    out = await scheduler.task_scheduler({"redis": redis, "job_id": "pending-1", "job_try": 1}, "s1")

    assert out is None
    assert redis.targets == []
    assert fake_redis._store[key][b"job_id"] != b"pending-1"


async def test_task_scheduler_refuses_a_hash_without_its_paused_flag(fake_redis, monkeypatch) -> None:
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type()))
    key = _seed(fake_redis, "s1")
    del fake_redis._store[key][b"paused"]
    redis = _EnqueueRecordingRedis(fake_redis)

    with pytest.raises(ScheduleStoreFormatError, match="arq schedule 's1' is stored in a format"):
        await scheduler.task_scheduler({"redis": redis, "job_id": "pending-1", "job_try": 1}, "s1")
    assert redis.targets == []


async def test_watchdog_records_a_hash_without_its_paused_flag_as_the_schedule_s_error(
    fake_redis, monkeypatch, bind_pool
) -> None:
    bind_pool(fake_redis)
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type(**{"status:lost": JobStatus.not_found})))
    key = _seed(fake_redis, "s1", job_id=b"lost")
    del fake_redis._store[key][b"paused"]

    await scheduler.recover_stalled_schedules({"redis": fake_redis})

    assert b"ScheduleStoreFormatError" in fake_redis._store[key][b"recovery_error"]
    assert fake_redis._store[key][b"job_id"] == b"lost"


async def test_task_scheduler_missing_key_fast_exits(fake_redis) -> None:
    out = await scheduler.task_scheduler({"redis": fake_redis, "job_id": "j", "job_try": 1}, "absent")
    assert out is None
    assert fake_redis.enqueued == []


async def test_task_scheduler_stale_job_skips_without_duplicate_run(fake_redis, monkeypatch) -> None:
    """A task_scheduler job that is no longer the schedule's recorded pending
    job (an arq retry after its own transition, or a replaced job whose abort
    was never processed) must not fire the target again."""
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type()))
    key = _seed(fake_redis, "s1", job_id=b"replacement-2")
    redis = _EnqueueRecordingRedis(fake_redis)

    out = await scheduler.task_scheduler({"redis": redis, "job_id": "pending-1", "job_try": 1}, "s1")

    assert out is None
    assert redis.targets == []
    assert fake_redis.enqueued == []
    assert fake_redis._store[key][b"job_id"] == b"replacement-2"


async def test_task_scheduler_aborted_marker_stops_run(fake_redis, monkeypatch) -> None:
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type()))
    _seed(fake_redis, "s1", aborted=b"pending-1")
    redis = _EnqueueRecordingRedis(fake_redis)

    out = await scheduler.task_scheduler({"redis": redis, "job_id": "pending-1", "job_try": 1}, "s1")

    assert out is None
    assert redis.targets == []
    assert fake_redis.enqueued == []


async def test_task_scheduler_crontab_realigns_past_slot(fake_redis, monkeypatch) -> None:
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type()))
    key = _seed(
        fake_redis,
        "s1",
        cron_or_interval=b"0 9 * * 1",
        last_scheduled_ts=b"1000.0",  # far in the past: slot after it already elapsed
    )
    redis = _EnqueueRecordingRedis(fake_redis)

    await scheduler.task_scheduler({"redis": redis, "job_id": "pending-1", "job_try": 1}, "s1")

    assert float(fake_redis._store[key][b"last_scheduled_ts"]) > datetime.now(UTC).timestamp()


async def test_task_scheduler_interval_realigns_when_far_behind(fake_redis, monkeypatch) -> None:
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type()))
    behind = datetime.now(UTC).timestamp() - 3600
    key = _seed(fake_redis, "s1", last_scheduled_ts=str(behind).encode())
    redis = _EnqueueRecordingRedis(fake_redis)

    await scheduler.task_scheduler({"redis": redis, "job_id": "pending-1", "job_try": 1}, "s1")

    # Realigned to now + 60, not the stale base + 60.
    assert float(fake_redis._store[key][b"last_scheduled_ts"]) > datetime.now(UTC).timestamp() + 30


async def test_task_scheduler_bad_last_scheduled_ts_treated_as_unset(fake_redis, monkeypatch) -> None:
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type()))
    key = _seed(fake_redis, "s1", last_scheduled_ts=b"not-a-number")
    redis = _EnqueueRecordingRedis(fake_redis)

    await scheduler.task_scheduler({"redis": redis, "job_id": "pending-1", "job_try": 1}, "s1")

    assert float(fake_redis._store[key][b"last_scheduled_ts"]) > datetime.now(UTC).timestamp() + 30


async def test_task_scheduler_defers_the_next_run_from_the_end_of_a_long_run(fake_redis, monkeypatch) -> None:
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type()))
    due = datetime.now(UTC).timestamp()
    key = _seed(fake_redis, "s1", last_scheduled_ts=str(due).encode())

    async def long_run(job: Any) -> str:
        await asyncio.sleep(1)
        return "ran"

    monkeypatch.setattr(scheduler, "wait_job_result", long_run)

    await scheduler.task_scheduler(
        {"redis": _EnqueueRecordingRedis(fake_redis), "job_id": "pending-1", "job_try": 1}, "s1"
    )

    assert float(fake_redis._store[key][b"last_scheduled_ts"]) == pytest.approx(due + 60)
    assert fake_redis.enqueued_opts[0]["_defer_by"] == pytest.approx(due + 60 - datetime.now(UTC).timestamp(), abs=0.5)


@pytest.mark.parametrize(
    ("cadence", "slot_ago", "next_in"),
    [
        (60, 10, (49, 50)),
        (60, 90, (-31, -30)),
        (60, 119, (-60, -59)),
        (60, 121, (59, 60)),
        ("* * * * *", 150, (0, 60)),
    ],
    ids=[
        "ahead",
        "interval-a-little-late",
        "interval-just-under-a-minute-late",
        "interval-just-over-a-minute-late",
        "crontab-late",
    ],
)
def test_the_next_slot_of_a_run_that_has_ended(cadence: int | str, slot_ago: float, next_in: tuple[int, int]) -> None:
    now = datetime.now(UTC)

    slot = scheduler._next_slot(cadence, now - timedelta(seconds=slot_ago))

    assert next_in[0] <= (slot - now).total_seconds() <= next_in[1] + 0.5


# -- recover_stalled_schedules --------------------------------------------------------------


@pytest.mark.parametrize(("next_run_in", "restarted_in"), [(7200, 7200), (-7200, 0)], ids=["ahead", "passed"])
async def test_watchdog_restarts_a_lost_job_at_its_next_run_or_at_once_when_that_passed(
    fake_redis, monkeypatch, next_run_in: float, restarted_in: float
) -> None:
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type(**{"status:lost": JobStatus.not_found})))
    now = datetime.now(UTC).timestamp()
    key = _seed(fake_redis, "s1", job_id=b"lost", last_scheduled_ts=str(now + next_run_in).encode())

    await scheduler.recover_stalled_schedules({"redis": fake_redis})

    assert float(fake_redis._store[key][b"last_scheduled_ts"]) == pytest.approx(now + restarted_in, abs=2)
    assert fake_redis.enqueued_opts[0]["_defer_by"] == pytest.approx(restarted_in, abs=2)


async def test_watchdog_restarts_lost_and_completed_jobs(fake_redis, monkeypatch) -> None:
    monkeypatch.setattr(
        scheduler,
        "job_handle",
        handle_of(
            _job_type(
                **{
                    "status:lost": JobStatus.not_found,
                    "status:done": JobStatus.complete,
                    "status:live": JobStatus.deferred,
                }
            )
        ),
    )
    lost = _seed(fake_redis, "lost", job_id=b"lost")
    done = _seed(fake_redis, "done", job_id=b"done")
    live = _seed(fake_redis, "live", job_id=b"live")
    paused = _seed(fake_redis, "paused", paused=b"true", job_id=b"lost")
    empty = _seed(fake_redis, "empty", job_id=b"")

    await scheduler.recover_stalled_schedules({"redis": fake_redis})

    assert fake_redis._store[lost][b"job_id"] != b"lost"
    assert fake_redis._store[done][b"job_id"] != b"done"
    assert fake_redis._store[live][b"job_id"] == b"live"
    assert fake_redis._store[paused][b"job_id"] == b"lost"
    assert fake_redis._store[empty][b"job_id"] != b""


async def test_watchdog_restarts_a_lost_job_of_a_schedule_named_with_a_colon(fake_redis, monkeypatch) -> None:
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type(**{"status:lost": JobStatus.not_found})))
    key = _seed(fake_redis, "team:lost", job_id=b"lost")

    await scheduler.recover_stalled_schedules({"redis": fake_redis})

    assert fake_redis._store[key][b"job_id"] != b"lost"
    assert fake_redis.enqueued == [("task_scheduler", "team:lost")]


class _RescheduleOnLockRedis:
    """A fake Redis whose per-schedule lock lets the schedule move on to ``next_job_id`` on entry.

    Models the schedule's own run rescheduling it after the watchdog read its hash.
    """

    def __init__(self, base: Any, key: str, next_job_id: bytes) -> None:
        self._base = base
        self._key = key
        self._next_job_id = next_job_id

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    @asynccontextmanager
    async def lock(self, *args: Any, **kwargs: Any) -> AsyncIterator[None]:
        self._base._store[self._key][b"job_id"] = self._next_job_id
        self._base._kv[job_key_prefix + self._next_job_id.decode()] = "definition"
        async with self._base.lock(*args, **kwargs):
            yield


@pytest.mark.parametrize("read_job_id", [b"done", b""], ids=["completed-run", "no-run"])
async def test_watchdog_leaves_a_schedule_rescheduled_after_its_read(fake_redis, monkeypatch, read_job_id) -> None:
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type(**{"status:done": JobStatus.complete})))
    key = _seed(fake_redis, "moved", job_id=read_job_id)

    await scheduler.recover_stalled_schedules({"redis": _RescheduleOnLockRedis(fake_redis, key, b"next")})

    assert fake_redis._store[key][b"job_id"] == b"next"
    assert fake_redis.enqueued == []


async def test_watchdog_leaves_a_run_enqueued_after_its_status_read(fake_redis, monkeypatch) -> None:
    """A transition has named its run in the hash but not yet enqueued it when the watchdog reads its status;
    by the time the watchdog holds the schedule lock the run is queued, so nothing is restarted."""
    monkeypatch.setattr(
        scheduler, "job_handle", handle_of(_job_type(**{"status:named": [JobStatus.not_found, JobStatus.deferred]}))
    )
    key = _seed(fake_redis, "named", job_id=b"named")

    await scheduler.recover_stalled_schedules({"redis": fake_redis})

    assert fake_redis._store[key][b"job_id"] == b"named"
    assert fake_redis.enqueued == []


async def test_watchdog_restarts_a_run_whose_definition_expired_in_its_queue(fake_redis, monkeypatch) -> None:
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type(**{"status:gone": JobStatus.queued})))
    key = _seed(fake_redis, "expired", job_id=b"gone", definition=False)

    await scheduler.recover_stalled_schedules({"redis": fake_redis})

    assert fake_redis._store[key][b"job_id"] != b"gone"
    assert fake_redis.enqueued == [("task_scheduler", "expired")]


class _MeetAtTheLock:
    """A Redis handle whose first schedule lock waits until every watchdog sharing ``barrier`` reaches its own,
    so each has read its candidates before any decides under the lock."""

    def __init__(self, base: Any, barrier: asyncio.Barrier) -> None:
        self._base = base
        self._barrier = barrier
        self._met = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    @asynccontextmanager
    async def lock(self, *args: Any, **kwargs: Any) -> AsyncIterator[None]:
        if not self._met:
            self._met = True
            await self._barrier.wait()
        async with self._base.lock(*args, **kwargs):
            yield


async def test_two_concurrent_watchdogs_restart_a_stalled_schedule_once(arq_redis) -> None:
    await ArqScheduleStore().write(
        ScheduleRecord(
            name="lost",
            target_kind="tool",
            target_name="t",
            cadence=IntervalCadence(every=3600),
            paused=False,
            ownership=SCHEDULE_OWNERSHIP,
        )
    )
    lost_run = (await arq_redis.hget("arq:schedule:lost", "job_id")).decode()
    await arq_redis.delete(job_key_prefix + lost_run)
    await arq_redis.zrem(SETTINGS_QUEUE, lost_run)

    barrier = asyncio.Barrier(2)
    await asyncio.gather(
        scheduler.recover_stalled_schedules({"redis": _MeetAtTheLock(arq_redis, barrier)}),
        scheduler.recover_stalled_schedules({"redis": _MeetAtTheLock(arq_redis, barrier)}),
    )

    restarted_run = (await arq_redis.hget("arq:schedule:lost", "job_id")).decode()
    assert restarted_run != lost_run
    assert [job.job_id for job in await arq_redis.queued_jobs(queue_name=SETTINGS_QUEUE)] == [restarted_run]


async def test_watchdog_does_not_resurrect_schedule_deleted_mid_recovery(fake_redis, monkeypatch) -> None:
    """A schedule deleted between the watchdog's stall check and its transition
    must stay deleted -- restarting it would recreate a partial hash."""
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type(**{"status:lost": JobStatus.not_found})))
    key = _seed(fake_redis, "lost", job_id=b"lost")
    redis = DeleteOnLockRedis(fake_redis, key)

    await scheduler.recover_stalled_schedules({"redis": redis})

    assert key not in fake_redis._store
    assert fake_redis.enqueued == []


async def test_watchdog_error_write_does_not_resurrect_deleted_schedule(fake_redis, monkeypatch) -> None:
    """A schedule deleted before the watchdog records its recovery error (a concurrent
    delete winning the per-schedule lock) must not be resurrected as a two-field zombie
    hash -- the existence check and the error write share that lock."""
    monkeypatch.setattr(
        scheduler, "job_handle", handle_of(_job_type(**{"status:boom": ConnectionError("probe failed")}))
    )
    key = _seed(fake_redis, "boom", job_id=b"boom")
    redis = DeleteOnLockRedis(fake_redis, key)

    await scheduler.recover_stalled_schedules({"redis": redis})

    assert key not in fake_redis._store


async def test_watchdog_error_on_one_schedule_does_not_stop_others(fake_redis, monkeypatch, caplog) -> None:
    monkeypatch.setattr(
        scheduler,
        "job_handle",
        handle_of(_job_type(**{"status:boom": ConnectionError("probe failed"), "status:lost": JobStatus.not_found})),
    )
    broken = _seed(fake_redis, "a_broken", job_id=b"boom")
    lost = _seed(fake_redis, "z_lost", job_id=b"lost")

    with caplog.at_level("ERROR", logger="tai42_backend_arq.scheduler"):
        await scheduler.recover_stalled_schedules({"redis": fake_redis})

    assert any("Watchdog error checking schedule" in record.message for record in caplog.records)
    assert fake_redis._store[broken][b"job_id"] == b"boom"
    assert fake_redis._store[lost][b"job_id"] != b"lost"


async def test_watchdog_records_unrecoverable_schedule(fake_redis, monkeypatch, bind_pool) -> None:
    bind_pool(fake_redis)
    monkeypatch.setattr(
        scheduler,
        "job_handle",
        handle_of(_job_type(**{"status:boom": ConnectionError("probe failed"), "status:lost": JobStatus.not_found})),
    )
    broken = _seed(fake_redis, "a_broken", job_id=b"boom")
    _seed(fake_redis, "z_lost", job_id=b"lost")

    await scheduler.recover_stalled_schedules({"redis": fake_redis})

    rows = {row["name"]: row for row in await backend_tools().backend_list_schedules()}
    error = rows["a_broken"]["error"]
    assert error is not None
    assert "probe failed" in error["message"]
    assert error["at_iso"] is not None
    # The broken schedule stays unrecovered; recovery of the other still proceeds.
    assert fake_redis._store[broken][b"job_id"] == b"boom"
    assert rows["z_lost"]["error"] is None


async def test_watchdog_clears_error_on_recovery(fake_redis, monkeypatch, bind_pool) -> None:
    bind_pool(fake_redis)
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type(**{"status:lost": JobStatus.not_found})))
    key = _seed(
        fake_redis,
        "lost",
        job_id=b"lost",
        recovery_error=b"ConnectionError('stale')",
        recovery_failed_at=b"2020-01-01T00:00:00+00:00",
    )

    await scheduler.recover_stalled_schedules({"redis": fake_redis})

    (row,) = await backend_tools().backend_list_schedules()
    assert row["error"] is None
    assert b"recovery_error" not in fake_redis._store[key]
    assert b"recovery_failed_at" not in fake_redis._store[key]


async def test_watchdog_clears_error_on_a_healthy_tick(fake_redis, monkeypatch) -> None:
    """A schedule that errored on one tick (transient probe fault) and is observed
    healthy on a later tick has both fields cleared without any restart."""
    monkeypatch.setattr(
        scheduler,
        "job_handle",
        handle_of(_job_type(**{"status:pending-1": [ConnectionError("transient probe fault"), JobStatus.deferred]})),
    )
    key = _seed(fake_redis, "s1")

    # Tick 1: the per-schedule probe raises a transient fault; the error is recorded.
    await scheduler.recover_stalled_schedules({"redis": fake_redis})
    assert b"transient probe fault" in fake_redis._store[key][b"recovery_error"]
    assert b"recovery_failed_at" in fake_redis._store[key]

    # Tick 2: the job reads healthy; both fields clear with no restart.
    await scheduler.recover_stalled_schedules({"redis": fake_redis})
    assert fake_redis._store[key][b"job_id"] == b"pending-1"
    assert b"recovery_error" not in fake_redis._store[key]
    assert b"recovery_failed_at" not in fake_redis._store[key]


async def test_backend_get_schedule_surfaces_recovery_error(fake_redis, monkeypatch, bind_pool) -> None:
    bind_pool(fake_redis)
    monkeypatch.setattr(
        scheduler,
        "job_handle",
        handle_of(_job_type(**{"status:boom": [ConnectionError("probe failed"), JobStatus.not_found]})),
    )
    _seed(fake_redis, "s1", job_id=b"boom")

    # Error tick: the per-schedule probe raises; the fault surfaces on the read door.
    await scheduler.recover_stalled_schedules({"redis": fake_redis})
    errored = await backend_tools().backend_get_schedule("s1")
    assert errored["error"] is not None
    assert "probe failed" in errored["error"]["message"]
    assert errored["error"]["at_iso"] is not None

    # Recovery tick: the schedule recovers and the read door reports it cleared.
    await scheduler.recover_stalled_schedules({"redis": fake_redis})
    recovered = await backend_tools().backend_get_schedule("s1")
    assert recovered["error"] is None


# -- every scheduler enqueue names the settings queue ----------------------------------


def _definition() -> dict[str, Any]:
    return {
        "target": "tool_execution",
        "args": orjson.dumps(["a"]),
        "kwargs": orjson.dumps({"backend_tool_name": "t", "backend_schedule_target_kind": "tool"}),
        "schedule": orjson.dumps({"kind": "interval", "every": 60.0, "relative": False}),
        "cron_or_interval": "60",
        "paused": "false",
        "ownership": SCHEDULE_OWNERSHIP_JSON,
    }


async def test_a_transition_on_a_labelled_workers_pool_enqueues_on_the_settings_queue(arq_redis) -> None:
    """A worker's pool defaults to that worker's own queue; the schedule's control job stays on the settings queue."""
    arq_redis.default_queue_name = f"{SETTINGS_QUEUE}.gpu"

    job = await scheduler.safe_schedule_transition(
        arq_redis, "s1", defer_by=60, last_scheduled_ts=0.0, mapping_updates=_definition()
    )

    assert await arq_redis.zscore(SETTINGS_QUEUE, job.job_id) is not None
    assert await arq_redis.zscore(f"{SETTINGS_QUEUE}.gpu", job.job_id) is None


async def test_a_schedule_fire_enqueues_its_target_on_the_settings_queue(
    settings_queue, fake_redis, monkeypatch
) -> None:
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_job_type()))
    _seed(fake_redis, "s1")
    redis = _EnqueueRecordingRedis(fake_redis)

    await scheduler.task_scheduler({"redis": redis, "job_id": "pending-1", "job_try": 1}, "s1")

    [(_function, _args, kwargs)] = redis.targets
    assert kwargs["_queue_name"] == settings_queue
    assert [opts["_queue_name"] for opts in fake_redis.enqueued_opts] == [settings_queue]
