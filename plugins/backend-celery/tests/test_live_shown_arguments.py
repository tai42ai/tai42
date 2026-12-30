"""Live verification: what a worker logs and lists of a job's arguments, beside what the job runs with.

An ``integration`` test on the live Redis broker ``TAI_TEST_CELERY_BROKER`` names; selected without it, it fails.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from typing import Any

import pytest
from celery.result import AsyncResult
from celery.signals import setup_logging

from tai42_backend_celery.core import inspection, task_door
from tai42_backend_celery.core.inspection import CeleryInspection
from tai42_backend_celery.core.task_door import CeleryTaskDoor
from tai42_backend_celery.core.tasks import TOOL_EXECUTION_TASK

from ._live_redis_worker import _app_on, _live_marks, _result

pytestmark = _live_marks()


async def test_a_worker_logs_and_lists_the_placeholder_for_a_secret_argument_its_job_runs_with(
    live_broker: str,
    monkeypatch: pytest.MonkeyPatch,
    run_worker: Any,
    secret_tool: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    queue = f"tai42-live-shown-{uuid.uuid4().hex}"
    monkeypatch.setenv("CELERY_QUEUE_NAME", queue)
    app = _app_on(monkeypatch, live_broker)
    app.conf.task_default_queue = queue
    ran: list[dict[str, Any]] = []
    end = threading.Event()

    # Celery gives every app the package's own task of this name, and keeps the first one registered.
    app.tasks.pop(TOOL_EXECUTION_TASK)

    @app.task(name=TOOL_EXECUTION_TASK, shared=False)
    def tool_execution(**kwargs: Any) -> None:
        ran.append(kwargs)
        assert end.wait(60)

    for module in (task_door, inspection):
        monkeypatch.setattr(module, "celery_app", app)
    monkeypatch.setattr(task_door, "tool_execution", tool_execution)

    def keep_logging(**_: Any) -> None:
        """A receiver keeps the worker from setting up logging, so the records reach ``caplog``."""

    setup_logging.connect(keep_logging)
    caplog.set_level(logging.INFO, logger="celery")
    run_worker(app, pool="threads", concurrency=1, loglevel="INFO")
    assert await asyncio.to_thread(_result, app, 30) == 5
    caplog.clear()
    given = {"backend_tool_name": secret_tool, "n": "job", "value": "s3cr3t"}
    shown = {**given, "value": "[secret]"}

    jobs = [await CeleryTaskDoor().submit((), given, {}, None) for _ in range(2)]
    try:
        views = CeleryInspection("celery")
        listed: list[Any] = []
        deadline = time.monotonic() + 30
        while len(listed) < 2:
            assert time.monotonic() < deadline, f"the worker never held both jobs: {listed}"
            replies = [await views.active_tasks(None), await views.reserved_tasks()]
            listed = [task for reply in replies for tasks in reply.values() for task in tasks]
    finally:
        end.set()
    for job in jobs:
        await asyncio.to_thread(AsyncResult(job, app=app).get, timeout=30, disable_sync_subtasks=False)

    assert ran == [given, given]
    assert [task["kwargs"] for task in listed] == [shown, shown]
    # A job's result is stored before its success is logged.
    logged: list[str] = []
    deadline = time.monotonic() + 30
    while len(logged) < 4:
        assert time.monotonic() < deadline, f"the worker never logged each job received and succeeded: {logged}"
        await asyncio.sleep(0.05)
        extras = [vars(record).get("data", {}) for record in caplog.records]
        logged = [extra["kwargs"] for extra in extras if extra.get("name") == TOOL_EXECUTION_TASK and "kwargs" in extra]
    assert logged == [str(shown)] * 4
    assert "s3cr3t" not in caplog.text
