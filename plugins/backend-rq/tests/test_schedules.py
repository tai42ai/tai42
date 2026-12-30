"""The shared schedule-apply path and the scheduler factory."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from croniter import CroniterBadDateError
from tai42_contract.backend import CrontabCadence, IntervalCadence

from tai42_backend_rq import schedules
from tai42_backend_rq.queue import TaskBudgetQueue
from tai42_backend_rq.schedules import (
    apply_normalized_schedule,
    interval_seconds,
    scheduler_for,
)

from .conftest import FakeSyncRedis


def test_interval_seconds_returns_whole_seconds():
    assert interval_seconds(IntervalCadence(every=60.0)) == 60
    assert interval_seconds(IntervalCadence(every=1)) == 1


@pytest.mark.parametrize("every", [0.5, 90.5])
def test_interval_seconds_rejects_unrepresentable_values(every: float):
    """The RQ scheduler recurs on ``int(interval)`` seconds: a fractional
    interval would silently drift, and a sub-second one would truncate to 0
    and never recur — both must raise instead."""
    with pytest.raises(ValueError, match="whole seconds"):
        interval_seconds(IntervalCadence(every=every))


def test_the_scheduler_moves_jobs_onto_the_task_budget_queue():
    scheduler = scheduler_for(object())
    assert scheduler.queue_class is TaskBudgetQueue


class RecordingScheduler:
    def __init__(self) -> None:
        self.schedule_calls: list[dict[str, Any]] = []

    def cancel(self, name: str) -> None:
        """The writer removes the name before it writes it."""

    def schedule(self, **kwargs: Any) -> None:
        self.schedule_calls.append(kwargs)


@pytest.fixture
def scheduler(monkeypatch: pytest.MonkeyPatch) -> RecordingScheduler:
    """The scheduler the writer builds, recording what it is asked to schedule."""
    recording = RecordingScheduler()
    monkeypatch.setattr(schedules, "scheduler_for", lambda connection: recording)
    return recording


def _func() -> None:
    pass


async def test_apply_interval_mirrors_meta(scheduler: RecordingScheduler):
    await apply_normalized_schedule(
        FakeSyncRedis(), IntervalCadence(every=60.0), _func, [1], {"a": 2}, "s1", description="d"
    )

    [call] = scheduler.schedule_calls
    # Whole seconds as an int — the exact value the RQ scheduler itself keeps
    # in the job meta, so the mirror reads back identically.
    assert call["interval"] == 60
    assert isinstance(call["interval"], int)
    assert call["meta"] == {"interval": 60}
    assert call["id"] == "s1"
    assert call["description"] == "d"
    assert call["args"] == [1]
    assert call["kwargs"] == {"a": 2}


async def test_apply_interval_rejects_fractional_seconds(scheduler: RecordingScheduler):
    with pytest.raises(ValueError, match="whole seconds"):
        await apply_normalized_schedule(
            FakeSyncRedis(), IntervalCadence(every=0.5), _func, [], {}, "s1", description="d"
        )
    # Nothing was written for the rejected schedule.
    assert scheduler.schedule_calls == []


async def test_apply_crontab_mirrors_meta(scheduler: RecordingScheduler):
    await apply_normalized_schedule(
        FakeSyncRedis(), CrontabCadence(minute="30", hour="6"), _func, [], {}, "s2", description="d"
    )

    [call] = scheduler.schedule_calls
    assert call["meta"] == {"cron_string": "30 6 * * *"}
    assert call["interval"] is None
    assert call["id"] == "s2"
    # No first run given: the crontab runs first at its next matching time in UTC, 06:30.
    first_run = call["scheduled_time"].astimezone(UTC)
    assert (first_run.hour, first_run.minute) == (6, 30)
    assert datetime.now(UTC) < first_run <= datetime.now(UTC) + timedelta(days=1)


_FIRST_RUN = datetime(2031, 5, 1, tzinfo=UTC)


async def test_apply_interval_runs_first_at_the_given_time_beside_the_extra_meta(scheduler: RecordingScheduler):
    await apply_normalized_schedule(
        FakeSyncRedis(),
        IntervalCadence(every=60),
        _func,
        [],
        {},
        "s1",
        description="d",
        extra_meta={"keep": 1},
        first_run_at=_FIRST_RUN,
    )

    [call] = scheduler.schedule_calls
    assert call["scheduled_time"] == _FIRST_RUN
    assert call["meta"] == {"keep": 1, "interval": 60}


async def test_apply_crontab_runs_first_at_the_given_time(scheduler: RecordingScheduler):
    await apply_normalized_schedule(
        FakeSyncRedis(),
        CrontabCadence(minute="30", hour="6"),
        _func,
        [],
        {},
        "s2",
        description="d",
        extra_meta={"keep": 1},
        first_run_at=_FIRST_RUN,
    )

    [call] = scheduler.schedule_calls
    assert call["scheduled_time"] == _FIRST_RUN
    assert call["meta"] == {"keep": 1, "cron_string": "30 6 * * *"}


async def test_apply_crontab_refuses_a_cron_string_that_matches_no_time(scheduler: RecordingScheduler):
    february_31 = CrontabCadence(day_of_month="31", month_of_year="2")
    with pytest.raises(CroniterBadDateError):
        await apply_normalized_schedule(
            FakeSyncRedis(), february_31, _func, [], {}, "s2", description="d", first_run_at=_FIRST_RUN
        )
    # Nothing was written for the refused schedule.
    assert scheduler.schedule_calls == []


def test_a_task_budget_queue_defaults_its_job_timeout_to_task_timeout(monkeypatch: pytest.MonkeyPatch):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("RQ_TASK_TIMEOUT", "77")
    reset_all_settings()
    try:
        queue = TaskBudgetQueue("default", connection=object())
        explicit = TaskBudgetQueue("default", connection=object(), default_timeout=5)
    finally:
        monkeypatch.delenv("RQ_TASK_TIMEOUT", raising=False)
        reset_all_settings()
    assert queue._default_timeout == 77
    assert explicit._default_timeout == 5


def test_a_job_moved_onto_the_queue_without_a_timeout_gets_the_budget(monkeypatch: pytest.MonkeyPatch):
    """rq gives a scheduled job without its own timeout the queue's default when it is moved."""
    from rq.job import Job
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("RQ_TASK_TIMEOUT", "77")
    reset_all_settings()
    try:
        queue = TaskBudgetQueue("default", connection=object())
    finally:
        monkeypatch.delenv("RQ_TASK_TIMEOUT", raising=False)
        reset_all_settings()
    job = Job.__new__(Job)
    job.timeout = None
    monkeypatch.setattr(queue, "get_redis_server_version", lambda: (7, 0, 0))
    queue._prepare_for_queue(job)
    assert job.timeout == 77
