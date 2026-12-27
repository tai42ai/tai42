"""Live verification: a job given a later time runs once, however long it is held.

kombu's Redis transport gives a delivery that stays unacknowledged longer than its
``visibility_timeout`` back to its queue; every worker does so as it connects, for all of them. Each
job here is held while that give-back is made over and over.

An ``integration`` test on the live Redis broker ``TAI_TEST_CELERY_BROKER`` names; selected without it, it fails.
"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from celery.result import AsyncResult

from tai42_backend_celery.core import held_jobs, inspection, task_door
from tai42_backend_celery.core.beat_scheduler import ProgressReportingScheduler
from tai42_backend_celery.core.task_door import CeleryTaskDoor
from tai42_backend_celery.core.tasks import TOOL_EXECUTION_TASK

from ._live_redis_worker import _app_on, _live_marks, _result

pytestmark = _live_marks()


def _give_back_overdue_deliveries(app: Any) -> None:
    """Give every delivery unacknowledged past the limit back to its queue, as a connecting worker does."""
    with app.connection_for_read() as connection:
        connection.default_channel.qos.restore_visible()


@contextmanager
def _beats(app: Any, count: int) -> Iterator[None]:
    """``count`` beats of ``app``, each ticking in a thread and taking no lock, so that they race for every run."""
    app.beat_reporter = lambda *, next_within: None
    stop = threading.Event()
    failures: list[Exception] = []

    def tick(scheduler: Any) -> None:
        try:
            while not stop.is_set():
                stop.wait(min(scheduler.tick(), 0.2))
        except Exception as failure:
            failures.append(failure)

    threads = []
    for _ in range(count):
        scheduler: Any = ProgressReportingScheduler(app, lazy=True)
        scheduler.lock_key = None
        threads.append(threading.Thread(target=tick, args=(scheduler,), daemon=True))
    for thread in threads:
        thread.start()
    try:
        yield
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=15)
    assert failures == []


@pytest.mark.parametrize(
    ("visibility_timeout", "beats"), [(1, 2), (60, 0)], ids=["held-past-the-timeout", "held-for-less-with-no-beat"]
)
async def test_a_job_given_a_later_time_runs_once(
    live_broker: str, monkeypatch: pytest.MonkeyPatch, run_worker: Any, visibility_timeout: int, beats: int
) -> None:
    held = 6.0
    name = f"tai42-live-held-{uuid.uuid4().hex}"
    monkeypatch.setenv("CELERY_QUEUE_NAME", name)
    monkeypatch.setenv("CELERY_REDBEAT_REDIS_URL", live_broker)
    monkeypatch.setenv("CELERY_REDBEAT_KEY_PREFIX", f"{name}:")
    app = _app_on(monkeypatch, live_broker)
    app.conf.task_default_queue = name
    app.conf.broker_transport_options = {
        **app.conf.broker_transport_options,
        "visibility_timeout": visibility_timeout,
    }
    runs: list[float] = []

    # Celery gives every app the package's own task of this name, and keeps the first one registered.
    app.tasks.pop(TOOL_EXECUTION_TASK)

    @app.task(name=TOOL_EXECUTION_TASK, shared=False)
    def tool_execution(text: str) -> str:
        runs.append(time.time())
        return text

    for module in (task_door, held_jobs):
        monkeypatch.setattr(module, "celery_app", app)
    monkeypatch.setattr(task_door, "tool_execution", tool_execution)
    run_worker(app)
    assert await asyncio.to_thread(_result, app, 30) == 5
    door = CeleryTaskDoor()

    with _beats(app, beats):
        due = time.time() + held
        job = await door.submit((), {"text": "held"}, {"countdown": held}, None)
        while time.time() < due - 1:
            await asyncio.sleep(0.5)
            await asyncio.to_thread(_give_back_overdue_deliveries, app)

        result = AsyncResult(door.task_id(job), app=app)
        assert await asyncio.to_thread(result.get, timeout=30, disable_sync_subtasks=False) == "held"
        # A second copy would be delivered and run within this time.
        await asyncio.sleep(3)

    assert len(runs) == 1, f"the job ran {len(runs)} times"
    assert runs[0] >= due - 0.1


async def test_a_nearer_job_is_listed_with_only_the_broker_and_result_addresses_given(
    live_broker: str, monkeypatch: pytest.MonkeyPatch, run_worker: Any
) -> None:
    """The schedule store's own default address is not this broker's, and nothing listens there."""
    for name in ("CELERY_REDBEAT_REDIS_URL", "TAI_DEFAULT_REDIS_URL"):
        monkeypatch.delenv(name, raising=False)
    queue = f"tai42-live-held-{uuid.uuid4().hex}"
    monkeypatch.setenv("CELERY_QUEUE_NAME", queue)
    app = _app_on(monkeypatch, live_broker)
    app.conf.task_default_queue = queue
    for module in (task_door, held_jobs, inspection):
        monkeypatch.setattr(module, "celery_app", app)
    monkeypatch.setattr(task_door, "tool_execution", app.tasks[TOOL_EXECUTION_TASK])
    run_worker(app)
    assert await asyncio.to_thread(_result, app, 30) == 5

    task_id = await CeleryTaskDoor().submit((), {}, {"countdown": 60.0}, None)

    deadline = time.monotonic() + 15
    while task_id not in (listed := await inspection.CeleryInspection("celery").scheduled_tasks()):
        assert time.monotonic() < deadline, f"task {task_id} was never listed: {listed}"
    await inspection.CeleryInspection("celery").cancel(task_id, terminate=False)
