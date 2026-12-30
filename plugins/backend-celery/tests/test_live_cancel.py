"""Live verification: the cancel of a running task on a pool that cannot end it or cannot hear the stop.

The ``threads`` pool cannot end a thread, so a worker running the task on it answers the revoke's
stop with an error; ``backend_cancel_task(terminate=True)`` raises that refusal rather than
replying that the task was stopped, and the task runs on to its end and its result. A ``solo``
worker reads no control message while it runs a task, so only the other workers answer the stop,
none of them with the task, and the reply says the stop is not confirmed while the task runs on
to its result. A cancel of a task that has failed sends no revoke, so the task keeps its failure.
A task canceled while a worker holds it for its time stays canceled once that worker has stopped and
another takes the queue.

An ``integration`` test on the live Redis broker ``TAI_TEST_CELERY_BROKER`` names; selected without it, it fails.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from celery.result import AsyncResult
from tai42_kit.backend import UnsupportedBackendTool

from tai42_backend_celery.core import inspection
from tai42_backend_celery.core.settings import celery_settings
from tai42_backend_celery.core.tasks import TOOL_EXECUTION_TASK

from ._live_redis_worker import _app_on, _live_marks, _result

_WORKER_PROGRAM = Path(__file__).with_name("_worker_process.py")

pytestmark = _live_marks()


def _is_active(app: Any, task_id: str) -> bool:
    active = app.control.inspect(timeout=1.0).active() or {}
    return any(task["id"] == task_id for tasks in active.values() for task in tasks)


def _until_active(app: Any, task_id: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not _is_active(app, task_id):
        assert time.monotonic() < deadline, f"task {task_id} never ran"


def _until_state(app: Any, task_id: str, state: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while AsyncResult(task_id, app=app).state != state:
        assert time.monotonic() < deadline, f"task {task_id} never reached {state}"
        time.sleep(0.1)


@contextmanager
def _worker_in_its_own_process(app: Any, queue: str) -> Iterator[None]:
    """A ``solo`` worker of the plugin app in its own process, consuming ``queue``; stopped warmly at the exit."""
    hostname = f"apart-{uuid.uuid4().hex}@live"
    process = subprocess.Popen([sys.executable, str(_WORKER_PROGRAM), queue, hostname])
    try:
        deadline = time.monotonic() + 30
        while hostname not in (app.control.inspect(timeout=1.0).ping() or {}):
            assert process.poll() is None, f"the worker process exited with {process.returncode}"
            assert time.monotonic() < deadline, "the worker process never answered a ping"
        yield
    finally:
        app.control.shutdown(destination=[hostname])
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise


async def test_a_stop_on_the_threads_pool_raises_the_worker_s_refusal(
    live_broker: str, monkeypatch, run_worker
) -> None:
    app = _app_on(monkeypatch, live_broker)
    monkeypatch.setattr(inspection, "celery_app", app)
    run_worker(app, pool="threads", concurrency=2)
    assert _result(app, timeout=30) == 5
    job = app.send_task("tests.live_async_sleep", args=(3.0,))
    _until_active(app, job.id)

    with pytest.raises(UnsupportedBackendTool) as refused:
        await inspection.CeleryInspection("celery").cancel(job.id, terminate=True)

    assert "backend_cancel_task with terminate on worker 'celery@" in str(refused.value)
    assert "whose pool cannot end a running task: NotImplementedError(" in str(refused.value)
    assert 'does not implement kill_job")' in str(refused.value)
    assert str(refused.value).endswith("; the task is revoked and runs to its end")
    assert _is_active(app, job.id)
    deadline = time.monotonic() + 30
    while _is_active(app, job.id):
        assert time.monotonic() < deadline, f"task {job.id} never ended"
    assert job.get(timeout=5, disable_sync_subtasks=False) == 3.0


async def test_a_stop_while_a_solo_worker_runs_the_task_is_not_confirmed(
    live_broker: str, monkeypatch, run_worker
) -> None:
    app = _app_on(monkeypatch, live_broker)
    monkeypatch.setattr(inspection, "celery_app", app)
    started = threading.Event()

    @app.task(name="tests.live_marked_sleep")
    def marked_sleep(seconds: float) -> float:
        started.set()
        time.sleep(seconds)
        return seconds

    run_worker(app)
    assert _result(app, timeout=30) == 5
    with _worker_in_its_own_process(app, queue=f"tai42-live-apart-{uuid.uuid4().hex}"):
        job = app.send_task("tests.live_marked_sleep", args=(3.0,))
        assert started.wait(timeout=30), f"task {job.id} never ran"

        reply = await inspection.CeleryInspection("celery").cancel(job.id, terminate=True)

        assert reply == f"Task {job.id} stop requested but not confirmed (status: REVOKED)"
        _until_state(app, job.id, "SUCCESS")
    assert AsyncResult(job.id, app=app).get(timeout=5, disable_sync_subtasks=False) == 3.0


async def test_a_cancel_of_a_failed_task_keeps_its_failure(live_broker: str, monkeypatch, run_worker) -> None:
    app = _app_on(monkeypatch, live_broker)
    monkeypatch.setattr(inspection, "celery_app", app)

    @app.task(name="tests.live_fail")
    def fail() -> None:
        raise ValueError("own failure")

    run_worker(app)
    job = app.send_task("tests.live_fail")
    _until_state(app, job.id, "FAILURE")

    reply = await inspection.CeleryInspection("celery").cancel(job.id, terminate=False)

    assert reply == f"Task {job.id} cannot be canceled (status: FAILURE)"
    with pytest.raises(ValueError, match="own failure"):
        AsyncResult(job.id, app=app).get(timeout=5, disable_sync_subtasks=False)


async def test_a_task_canceled_before_it_started_does_not_run_on_the_next_worker(
    live_broker: str, monkeypatch, run_worker, stub_app
) -> None:
    app = _app_on(monkeypatch, live_broker)
    monkeypatch.setattr(inspection, "celery_app", app)
    stub_app.tools.run_result = "ran"

    def send(text: str) -> Any:
        kwargs = {celery_settings().tool_name_arg: "my_tool", "text": text}
        return app.send_task(TOOL_EXECUTION_TASK, kwargs=kwargs, countdown=15)

    with _worker_in_its_own_process(app, queue=app.conf.task_default_queue):
        canceled, kept = send("canceled"), send("kept")
        view = inspection.CeleryInspection("celery")
        deadline = time.monotonic() + 10
        while not {canceled.id, kept.id} <= {
            held["request"]["id"]
            for tasks in (app.control.inspect(timeout=1.0).scheduled() or {}).values()
            for held in tasks
        }:
            assert time.monotonic() < deadline, "the worker never held both tasks"
        assert await view.cancel(canceled.id, terminate=False) == f"Task {canceled.id} revoked"

    run_worker(app)
    assert kept.get(timeout=45, disable_sync_subtasks=False) == "ran"
    # The canceled task was due first; it has had its turn once a task sent now has run.
    assert _result(app, timeout=30) == 5
    assert stub_app.tools.run_calls == [("my_tool", {"text": "kept"})]
    assert AsyncResult(canceled.id, app=app).state == "REVOKED"
