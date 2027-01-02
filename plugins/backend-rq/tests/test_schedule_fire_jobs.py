"""Each fire of a repeating rq schedule is a job of its own, so a fire run again delivers its one input.

A fire's input is keyed by the id of the job that runs it. The beat moves each due fire onto the queue
as a new job and keeps the schedule's own job in the scheduler for the next run; a fire's job requeued
from rq's failed registry (``rq requeue``, the dashboard's requeue) runs under the same id again.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from rq import Queue, SimpleWorker
from rq.job import Job, JobStatus
from rq.registry import FailedJobRegistry
from rq_scheduler import scheduler as vendor_scheduler
from tai42_contract.backend import CrontabCadence, IntervalCadence, ScheduleRecord, StoredSchedule
from tai42_contract.sessions import HandedInput
from tai42_kit.backend.testing import RecordingFireStore, schedule_store_on
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_DOOR_ARG,
    SCHEDULE_INPUT_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_TARGET_KIND_ARG,
)

from tai42_backend_rq import fire_scheduler, schedule_store, schedules
from tai42_backend_rq.beat import HostedScheduler
from tai42_backend_rq.job_loop import PrivateLoopJob
from tai42_backend_rq.queue import TaskBudgetQueue
from tai42_backend_rq.schedule_store import RqScheduleStore
from tai42_backend_rq.schedules import apply_normalized_schedule, scheduler_for
from tai42_backend_rq.settings import rq_settings
from tai42_backend_rq.tasks import tool_execution

from .conftest import SCHEDULE_OWNERSHIP

_SCHEDULE = "nightly"


class _HeldInputs:
    """The hand-over's write as it keeps one input per id: an input id it holds answers the input it holds.

    ``failure``, when set, is raised once in place of the next write, as a worker that dies before it.
    """

    def __init__(self) -> None:
        self.inputs: dict[str, HandedInput] = {}
        self.failure: Exception | None = None

    async def hand_over_record_input(self, fire: Any) -> HandedInput:
        held = self.inputs.get(fire.input_id)
        if held is not None:
            return held
        if self.failure is not None:
            failure, self.failure = self.failure, None
            raise failure
        handed = HandedInput(session_id=fire.target_name, input_id=fire.input_id, turn=len(self.inputs) + 1)
        self.inputs[fire.input_id] = handed
        return handed


@pytest.fixture
def held(app: Any, monkeypatch: pytest.MonkeyPatch) -> _HeldInputs:
    inputs = _HeldInputs()
    monkeypatch.setattr(app.interactions, "hand_over_record_input", inputs.hand_over_record_input)
    return inputs


@pytest.fixture
def fire_store() -> Iterator[None]:
    store = RecordingFireStore(
        StoredSchedule(name=_SCHEDULE, cadence=IntervalCadence(every=60), paused=False, ownership=SCHEDULE_OWNERSHIP)
    )
    with schedule_store_on(store, rq_settings):
        yield


def _schedule(conn: Any) -> Job:
    """A repeating schedule at an agent, as the schedule store writes one."""
    return scheduler_for(conn).schedule(
        scheduled_time=datetime.now(UTC) - timedelta(seconds=1),
        func=tool_execution,
        kwargs={
            rq_settings().tool_name_arg: "helper",
            SCHEDULE_DOOR_ARG: _SCHEDULE,
            SCHEDULE_TARGET_KIND_ARG: "agent",
            SCHEDULE_INPUT_ARG: {"text": "the nightly digest", "attachments": []},
            SCHEDULE_RUNS_AS_ARG: "svc",
            SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1",
        },
        interval=60,
        id=_SCHEDULE,
        meta={"interval": 60},
    )


def _fire(conn: Any) -> None:
    """Make the schedule due, then move its fire onto its queue, as a pass of the beat does."""
    scheduler = scheduler_for(conn)
    conn.zadd(scheduler.scheduled_jobs_key, {_SCHEDULE: fire_scheduler.datetime.now(UTC).timestamp()})
    scheduler.enqueue_job(scheduler.job_class.fetch(_SCHEDULE, connection=conn))


def _queue(conn: Any) -> Queue:
    return Queue(rq_settings().queue_name, connection=conn)


def _take_next(conn: Any) -> Job:
    """Take the next job off the queue, as a worker does."""
    dequeued = Queue.dequeue_any([_queue(conn)], timeout=None, connection=conn, job_class=PrivateLoopJob)
    assert dequeued is not None
    job, _ = dequeued
    return job


def _run_next(conn: Any) -> tuple[Job, Any]:
    """Take the next job off the queue and run its body, as a worker does; the job and what it returned."""
    job = _take_next(conn)
    return job, job.perform()


def _fail_and_requeue(conn: Any, job: Job) -> None:
    """Record ``job`` failed, as rq does a job whose worker died, then requeue it as ``rq requeue`` does."""
    registry = FailedJobRegistry(queue=_queue(conn))
    job.set_status(JobStatus.FAILED)
    registry.add(job, exc_string="the work-horse died")
    registry.requeue(job.id)


def test_a_fire_is_a_job_of_its_own_and_the_schedule_s_job_stays_for_the_next_run(rq_server: Any) -> None:
    _schedule(rq_server)
    _fire(rq_server)

    (fire_id,) = _queue(rq_server).job_ids
    assert fire_id != _SCHEDULE
    assert _SCHEDULE in scheduler_for(rq_server)
    assert Job.fetch(fire_id, connection=rq_server).kwargs == Job.fetch(_SCHEDULE, connection=rq_server).kwargs


@pytest.mark.usefixtures("fire_store")
def test_a_fire_requeued_after_its_input_was_written_delivers_no_second_input(
    rq_server: Any, held: _HeldInputs
) -> None:
    _schedule(rq_server)
    _fire(rq_server)
    first, first_answer = _run_next(rq_server)

    _fail_and_requeue(rq_server, first)
    again, again_answer = _run_next(rq_server)

    assert again.id == first.id
    assert list(held.inputs) == [first.id]
    assert again_answer == first_answer == {"session_id": "helper", "input_id": first.id, "turn": 1}


@pytest.mark.usefixtures("fire_store")
def test_a_fire_requeued_after_it_failed_before_its_input_was_written_delivers_one_input(
    rq_server: Any, held: _HeldInputs
) -> None:
    _schedule(rq_server)
    _fire(rq_server)
    held.failure = RuntimeError("the worker died before the write")
    fire = _take_next(rq_server)
    with pytest.raises(RuntimeError, match="before the write"):
        fire.perform()
    assert held.inputs == {}

    _fail_and_requeue(rq_server, fire)
    again, answer = _run_next(rq_server)

    assert again.id == fire.id
    assert list(held.inputs) == [again.id]
    assert answer == {"session_id": "helper", "input_id": again.id, "turn": 1}


@pytest.mark.usefixtures("fire_store")
def test_two_fires_of_one_schedule_are_two_jobs_delivering_two_inputs(rq_server: Any, held: _HeldInputs) -> None:
    _schedule(rq_server)
    _fire(rq_server)
    _fire(rq_server)

    (first, _), (second, _) = _run_next(rq_server), _run_next(rq_server)

    assert first.id != second.id
    assert list(held.inputs) == [first.id, second.id]


def _failing_schedule(conn: Any, **cadence: Any) -> None:
    """A schedule whose every fire fails, on ``cadence`` (``interval`` seconds or a ``cron_string``)."""
    if "cron_string" in cadence:
        cron = CrontabCadence.model_validate({"expression": cadence["cron_string"]})
        asyncio.run(
            apply_normalized_schedule(conn, cron, "json.loads", ["{"], {}, _SCHEDULE, description="a job that fails")
        )
        return
    scheduler_for(conn).schedule(
        scheduled_time=datetime.now(UTC) - timedelta(seconds=1),
        func="json.loads",
        args=["{"],
        interval=cadence["interval"],
        id=_SCHEDULE,
    )


def test_a_failed_fire_s_job_and_result_are_kept_one_interval_of_its_schedule(rq_server: Any) -> None:
    _failing_schedule(rq_server, interval=60)
    _fire(rq_server)
    (fire_id,) = _queue(rq_server).job_ids

    SimpleWorker([_queue(rq_server)], connection=rq_server).work(burst=True, with_scheduler=False)

    assert Job.fetch(fire_id, connection=rq_server).get_status() == JobStatus.FAILED
    assert 0 < rq_server.ttl(f"rq:job:{fire_id}") <= 60
    assert 0 < rq_server.ttl(f"rq:results:{fire_id}") <= 60


def test_a_failed_cron_fire_is_kept_for_the_time_from_its_fire_to_its_schedule_s_next_matching_time(
    rq_server: Any,
) -> None:
    _failing_schedule(rq_server, cron_string="* * * * *")
    _fire(rq_server)
    (fire_id,) = _queue(rq_server).job_ids

    SimpleWorker([_queue(rq_server)], connection=rq_server).work(burst=True, with_scheduler=False)

    assert Job.fetch(fire_id, connection=rq_server).get_status() == JobStatus.FAILED
    assert 0 < rq_server.ttl(f"rq:job:{fire_id}") <= 60
    assert 0 < rq_server.ttl(f"rq:results:{fire_id}") <= 60


@pytest.fixture
def new_york_clock(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Sets the host in America/New_York, the create's and the re-arm's clock reading the given local wall time.

    The wall time's ``fold`` is kept.
    """
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()

    def _read(reading: datetime) -> None:
        class _Clock(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return reading if tz is None else reading.astimezone(tz)

        monkeypatch.setattr(fire_scheduler, "datetime", _Clock)
        monkeypatch.setattr(schedules, "datetime", _Clock)

    yield _read
    monkeypatch.undo()
    time.tzset()


def _next_run(conn: Any) -> datetime:
    """The schedule's next run, as the scheduler's zset holds it."""
    return datetime.fromtimestamp(conn.zscore(scheduler_for(conn).scheduled_jobs_key, _SCHEDULE), UTC)


def _re_armed(conn: Any) -> tuple[datetime, int | None]:
    """The schedule's next run and its fire's failure time to live, after one fire."""
    _fire(conn)
    (fire_id,) = _queue(conn).job_ids
    return _next_run(conn), Job.fetch(fire_id, connection=conn).failure_ttl


def test_a_cron_schedule_on_a_host_off_utc_runs_first_at_its_next_match_in_utc(
    rq_server: Any, new_york_clock: Any
) -> None:
    new_york_clock(datetime(2026, 3, 8, 1, 30))
    _failing_schedule(rq_server, cron_string="30 2 * * *")

    assert _next_run(rq_server) == datetime(2026, 3, 9, 2, 30, tzinfo=UTC)


def test_a_cron_schedule_on_a_host_off_utc_re_arms_at_its_next_match_in_utc(
    rq_server: Any, new_york_clock: Any
) -> None:
    new_york_clock(datetime(2026, 3, 8, 1, 30))
    _failing_schedule(rq_server, cron_string="30 2 * * *")

    assert _re_armed(rq_server) == (datetime(2026, 3, 9, 2, 30, tzinfo=UTC), 72000)


@pytest.mark.parametrize(
    ("cron_string", "wall"),
    [
        ("* * * * *", datetime(2026, 11, 1, 1, 30, fold=0)),
        ("* * * * *", datetime(2026, 11, 1, 1, 30, fold=1)),
        ("*/15 * * * *", datetime(2026, 11, 1, 1, 59, fold=0)),
        ("30 2 * * *", datetime(2026, 3, 8, 1, 30)),
    ],
)
def test_a_cron_schedule_s_first_run_is_its_re_arm_from_the_same_instant(
    rq_server: Any, new_york_clock: Any, cron_string: str, wall: datetime
) -> None:
    new_york_clock(wall)
    _failing_schedule(rq_server, cron_string=cron_string)
    first_run = _next_run(rq_server)

    re_armed, _ = _re_armed(rq_server)

    assert first_run == re_armed


@pytest.mark.parametrize("seconds", [1, 60])
def test_an_interval_schedule_fires_at_the_pass_one_interval_on(
    rq_server: Any, monkeypatch: pytest.MonkeyPatch, seconds: int
) -> None:
    first_pass = datetime(2026, 3, 8, 1, 30, 0, 700_000, tzinfo=UTC)
    reading = [first_pass]

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return reading[0].astimezone(tz)

        @classmethod
        def utcnow(cls) -> datetime:
            return reading[0].replace(tzinfo=None)

    monkeypatch.setattr(fire_scheduler, "datetime", _Clock)
    monkeypatch.setattr(vendor_scheduler, "datetime", _Clock)
    scheduler = scheduler_for(rq_server)
    scheduler.schedule(first_pass, "os.getpid", interval=seconds, id=_SCHEDULE)

    fires: list[int] = []
    for passed in (0, seconds, 2 * seconds):
        reading[0] = first_pass + timedelta(seconds=passed)
        scheduler.enqueue_jobs()
        fires.append(_queue(rq_server).count)

    assert fires == [1, 2, 3]


# --- the store's run by hand and its new cadence, over the real scheduler ---------------


@pytest.fixture
def store(rq_server: Any, monkeypatch: pytest.MonkeyPatch) -> RqScheduleStore:
    monkeypatch.setattr(schedule_store, "client_ctx", client_ctx_yielding(rq_server))
    return RqScheduleStore()


async def _written(store: RqScheduleStore, cadence: IntervalCadence | CrontabCadence) -> None:
    await store.write(
        ScheduleRecord(
            name=_SCHEDULE,
            target_kind="tool",
            target_name="echo",
            cadence=cadence,
            paused=False,
            ownership=SCHEDULE_OWNERSHIP,
        )
    )


@pytest.mark.parametrize(
    "cadence", [IntervalCadence(every=3600), CrontabCadence(minute="0")], ids=["interval", "crontab"]
)
@pytest.mark.parametrize("next_run_set", [False, True], ids=["on-the-cadence", "next-run-set"])
async def test_a_run_by_hand_queues_one_job_and_keeps_the_next_run(
    rq_server: Any, store: RqScheduleStore, cadence: IntervalCadence | CrontabCadence, next_run_set: bool
) -> None:
    await _written(store, cadence)
    if next_run_set:
        await store.update(
            _SCHEDULE, cadence=None, next_run_at_ts=(datetime.now(UTC) + timedelta(seconds=90)).timestamp()
        )
    else:
        # Off what a re-arm from now would give, for either cadence.
        rq_server.zincrby(scheduler_for(rq_server).scheduled_jobs_key, -7, _SCHEDULE)
    before = _next_run(rq_server)

    assert await store.run_now(_SCHEDULE) is True

    (fire_id,) = _queue(rq_server).job_ids
    assert _next_run(rq_server) == before
    assert Job.fetch(fire_id, connection=rq_server).func_name == Job.fetch(_SCHEDULE, connection=rq_server).func_name


async def test_a_run_by_hand_of_an_overdue_schedule_keeps_its_failure_one_interval(
    rq_server: Any, store: RqScheduleStore
) -> None:
    await _written(store, IntervalCadence(every=60))
    await store.update(_SCHEDULE, cadence=None, next_run_at_ts=(datetime.now(UTC) - timedelta(hours=1)).timestamp())
    await store.run_now(_SCHEDULE)
    (fire_id,) = _queue(rq_server).job_ids
    assert Job.fetch(fire_id, connection=rq_server).failure_ttl == 60


# rq-scheduler 0.14.0 reads the clock through the deprecated ``datetime.utcnow``.
@pytest.mark.filterwarnings("ignore:datetime.datetime.utcnow:DeprecationWarning")
async def test_a_new_interval_alone_first_runs_one_interval_on(rq_server: Any, store: RqScheduleStore) -> None:
    await _written(store, CrontabCadence(minute="0"))
    before = datetime.now(UTC)

    assert await store.update(_SCHEDULE, cadence=IntervalCadence(every=7200), next_run_at_ts=None) is True

    ahead = (_next_run(rq_server) - before).total_seconds()
    assert 7199 <= ahead <= 7205
    scheduler_for(rq_server).enqueue_jobs()
    assert _queue(rq_server).job_ids == []


@pytest.fixture
def renamed_queue(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    """Sets the queue name the settings give, as a changed ``RQ_QUEUE_NAME`` does."""

    def _rename(name: str) -> None:
        monkeypatch.setenv("RQ_QUEUE_NAME", name)
        reset_all_settings()

    yield _rename
    monkeypatch.undo()
    reset_all_settings()


@pytest.mark.filterwarnings("ignore:datetime.datetime.utcnow:DeprecationWarning")
@pytest.mark.parametrize("by_hand", [False, True], ids=["by-the-beat", "by-hand"])
async def test_a_schedule_stored_under_another_queue_name_fires_onto_the_current_queue(
    rq_server: Any, store: RqScheduleStore, renamed_queue: Callable[[str], None], by_hand: bool
) -> None:
    renamed_queue("before")
    await _written(store, IntervalCadence(every=60))
    renamed_queue("after")

    if by_hand:
        await store.run_now(_SCHEDULE)
    else:
        await store.update(_SCHEDULE, cadence=None, next_run_at_ts=datetime.now(UTC).timestamp())
        HostedScheduler(
            connection=rq_server,
            interval=1.0,
            queue_class=TaskBudgetQueue,
            report_progress=lambda *, next_within: None,
            stop=threading.Event(),
        ).enqueue_jobs()

    assert Queue("before", connection=rq_server).job_ids == []
    (fire_id,) = Queue("after", connection=rq_server).job_ids
    assert Job.fetch(fire_id, connection=rq_server).origin == "after"
