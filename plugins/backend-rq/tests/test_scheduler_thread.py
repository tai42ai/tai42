"""Every pool's worker runs rq's scheduler as a thread of its own process.

rq forks its scheduler as a child; the worker starts it on a thread of the worker process
instead, so the scheduler registers this process's pid, holds the queue's scheduler lock from
here, and a stop joins the thread, releasing the lock and deleting the scheduler's key. A lock
another thread holds as the scheduler starts delays it only until that thread lets go. A thread
that loses Redis goes on once Redis answers, and one that dies is restarted by the worker's
maintenance pass.

The restart case is an ``integration`` test against the live Redis ``TAI_TEST_RQ_REDIS`` names; selected without it,
it fails.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import fakeredis
import pytest
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from rq import Queue
from rq.scheduler import RQScheduler

from tai42_backend_rq import worker_pools
from tai42_backend_rq.scheduler_thread import ThreadedScheduler


def _no_report(*, next_within: float) -> None:
    """A progress reporter that drops every report."""


_PoolWorker = worker_pools.CustomRQWorker | worker_pools.CustomRQSimpleWorker

_each_pool = pytest.mark.parametrize(
    "worker_class",
    [
        pytest.param(worker_pools.CustomRQWorker, id="prefork"),
        pytest.param(worker_pools.CustomRQSimpleWorker, id="solo"),
        pytest.param(worker_pools.CustomRQGeventWorker, id="gevent"),
    ],
)


def _pool_worker(worker_class: type[_PoolWorker]) -> tuple[_PoolWorker, Queue, fakeredis.FakeStrictRedis]:
    conn = fakeredis.FakeStrictRedis(server=fakeredis.FakeServer())
    queue = Queue("q", connection=conn)
    return worker_class([queue], connection=conn, report_progress=_no_report), queue, conn


def _scheduler_thread(scheduler: RQScheduler | None) -> threading.Thread:
    """The thread ``scheduler`` runs on, failing the test at once when it runs as anything else.

    A scheduler forked as a child never sees the stop flag set in this process, so a stop's join, and
    the interpreter's exit-time join of its children, would wait on it for ever; such a child is
    killed before the test fails.
    """
    runner = None if scheduler is None else scheduler._process
    if isinstance(runner, threading.Thread):
        return runner
    if runner is not None:
        runner.kill()
        runner.join()
    pytest.fail(f"the scheduler runs as {type(runner).__name__}, not a thread of this process")


def _wait_for(predicate: Callable[[], object], *, within: float = 5.0) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


@_each_pool
def test_the_worker_runs_rq_s_scheduler_on_a_thread_of_its_own_process(worker_class: type[_PoolWorker]) -> None:
    worker, _, conn = _pool_worker(worker_class)

    worker._start_scheduler(False, "INFO")
    scheduler = worker.scheduler
    thread = _scheduler_thread(scheduler)
    assert isinstance(scheduler, ThreadedScheduler)
    try:
        assert thread.is_alive()
        assert _wait_for(lambda: conn.exists(scheduler.key)), "the scheduler never registered its birth"
        assert int(conn.hget(scheduler.key, "pid")) == os.getpid()  # pyright: ignore[reportArgumentType]
        assert conn.get(ThreadedScheduler.get_locking_key("q")) == scheduler.name.encode()
    finally:
        worker.stop_scheduler()

    assert not thread.is_alive()
    assert not conn.exists(ThreadedScheduler.get_locking_key("q"))
    assert not conn.exists(scheduler.key)


@_each_pool
def test_a_stop_ends_a_scheduler_started_while_another_thread_held_a_lock_it_takes(
    monkeypatch: pytest.MonkeyPatch, worker_class: type[_PoolWorker]
) -> None:
    worker, _, conn = _pool_worker(worker_class)
    lock = threading.Lock()
    register_birth = RQScheduler.register_birth

    def register_birth_under_the_lock(self: RQScheduler) -> None:
        with lock:
            register_birth(self)

    monkeypatch.setattr(RQScheduler, "register_birth", register_birth_under_the_lock)
    held, scheduler_started = threading.Event(), threading.Event()

    def hold() -> None:
        with lock:
            held.set()
            scheduler_started.wait(5.0)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert held.wait(5.0)
    worker._start_scheduler(False, "INFO")
    scheduler = worker.scheduler
    assert scheduler is not None
    runner = scheduler._process
    assert runner is not None
    scheduler_started.set()
    holder.join(5.0)

    stop = threading.Thread(target=worker.stop_scheduler, daemon=True)
    stop.start()
    stop.join(5.0)
    stopped = not stop.is_alive()
    if not stopped and not isinstance(runner, threading.Thread):
        runner.kill()
        stop.join(5.0)

    assert stopped, "the stop still waits for the scheduler"
    assert not conn.exists(RQScheduler.get_locking_key("q"))


@_each_pool
def test_a_burst_worker_enqueues_the_due_jobs_and_starts_no_thread(worker_class: type[_PoolWorker]) -> None:
    worker, queue, conn = _pool_worker(worker_class)
    job = queue.enqueue_at(datetime.now(UTC) - timedelta(seconds=1), "builtins.len", "x")

    worker._start_scheduler(True, "INFO")

    scheduler = worker.scheduler
    assert isinstance(scheduler, ThreadedScheduler)
    assert scheduler._process is None
    assert queue.get_job_ids() == [job.id]
    assert not conn.exists(ThreadedScheduler.get_locking_key("q"))
    assert not conn.exists(scheduler.key)


@pytest.mark.parametrize("error", [RedisConnectionError, RedisTimeoutError])
@_each_pool
def test_a_delayed_job_is_moved_at_its_time_after_a_pass_that_lost_redis(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    worker_class: type[_PoolWorker],
    error: type[Exception],
) -> None:
    worker, queue, conn = _pool_worker(worker_class)
    enqueue_scheduled_jobs = ThreadedScheduler.enqueue_scheduled_jobs
    failed: list[str] = []

    def lose_redis_once(self: ThreadedScheduler) -> None:
        if not failed:
            failed.append("pass")
            raise error("redis went away")
        enqueue_scheduled_jobs(self)

    monkeypatch.setattr(ThreadedScheduler, "enqueue_scheduled_jobs", lose_redis_once)
    monkeypatch.setattr(threading, "excepthook", lambda hook_args: None)
    worker._start_scheduler(False, "INFO")
    thread = _scheduler_thread(worker.scheduler)
    try:
        assert _wait_for(lambda: failed)
        job = queue.enqueue_in(timedelta(seconds=1), "builtins.len", "x")
        assert _wait_for(lambda: job.id in queue.get_job_ids()), "the delayed job was never moved"
        assert "redis went away" in caplog.text
    finally:
        worker.stop_scheduler()

    assert not thread.is_alive()
    assert not conn.exists(ThreadedScheduler.get_locking_key("q"))


@_each_pool
def test_a_stop_ends_a_scheduler_that_cannot_reach_redis(
    monkeypatch: pytest.MonkeyPatch, worker_class: type[_PoolWorker]
) -> None:
    worker, _, _ = _pool_worker(worker_class)
    failed: list[str] = []

    def lose_redis(self: ThreadedScheduler) -> None:
        failed.append("pass")
        raise RedisConnectionError("redis went away")

    monkeypatch.setattr(ThreadedScheduler, "heartbeat", lose_redis)
    monkeypatch.setattr(threading, "excepthook", lambda hook_args: None)
    worker._start_scheduler(False, "INFO")
    thread = _scheduler_thread(worker.scheduler)
    assert _wait_for(lambda: len(failed) > 1), "the scheduler did not go on after a failed pass"

    stop = threading.Thread(target=worker.stop_scheduler, daemon=True)
    stop.start()
    stop.join(5.0)

    assert not stop.is_alive(), "the stop still waits for the scheduler"
    assert not thread.is_alive()


@pytest.mark.integration
@_each_pool
def test_the_maintenance_pass_restarts_a_scheduler_thread_that_died(
    monkeypatch: pytest.MonkeyPatch, worker_class: type[_PoolWorker], live_redis: str
) -> None:
    conn = Redis.from_url(live_redis)
    queue = Queue(f"scheduler-restart-{uuid.uuid4().hex}", connection=conn)
    lock_key = ThreadedScheduler.get_locking_key(queue.name)
    worker = worker_class([queue], connection=conn, report_progress=_no_report)
    crashes: list[BaseException | None] = []
    monkeypatch.setattr(threading, "excepthook", lambda hook_args: crashes.append(hook_args.exc_value))

    worker._start_scheduler(False, "INFO")
    scheduler = worker.scheduler
    first = _scheduler_thread(scheduler)
    assert isinstance(scheduler, ThreadedScheduler)
    try:
        enqueue_scheduled_jobs = scheduler.enqueue_scheduled_jobs

        def crash_once() -> None:
            if not crashes:
                raise RuntimeError("scheduler pass failed")
            enqueue_scheduled_jobs()

        monkeypatch.setattr(scheduler, "enqueue_scheduled_jobs", crash_once)
        assert _wait_for(lambda: not first.is_alive()), "the scheduler thread never died"
        assert [str(exc) for exc in crashes] == ["scheduler pass failed"]
        assert conn.get(lock_key) == scheduler.name.encode()

        worker.last_cleaned_at = datetime.now(UTC) - timedelta(hours=1)
        worker.run_maintenance_tasks()

        second = _scheduler_thread(scheduler)
        assert second is not first
        assert second.is_alive(), "the maintenance pass did not restart the scheduler thread"
        job = queue.enqueue_in(timedelta(seconds=1), "builtins.len", "x")
        assert _wait_for(lambda: job.id in queue.get_job_ids()), "the restarted scheduler never moved the delayed job"
    finally:
        worker.stop_scheduler()
        queue.empty()

    assert not second.is_alive()
    assert not conn.exists(lock_key)
    assert not conn.exists(scheduler.key)
