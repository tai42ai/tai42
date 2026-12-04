"""The RQ task door: the task options mapped onto RQ's enqueue API, and the wait on a job."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import fakeredis
import pytest
from rq.job import Job, JobStatus
from tai42_contract.backend import TaskWaitTimeoutError
from tai42_kit.backend import CallbackSchema
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.worker_secret_capability import WORKER_SECRET_CAPABILITY_ARG

from tai42_backend_rq import task_door
from tai42_backend_rq.queue import TaskBudgetQueue
from tai42_backend_rq.task_door import RqTaskDoor
from tai42_backend_rq.tasks import callback_job, tool_execution

from .conftest import (
    cancel_mid_wait,
    count_job_reads,
    failed_job,
    finished_job,
    finished_job_result_gone,
    job_in,
    make_client_ctx,
    queued_job,
)


@pytest.fixture
def conn() -> fakeredis.FakeRedis:
    return fakeredis.FakeRedis(server=fakeredis.FakeServer())


async def test_a_cancelled_wait_reads_the_job_no_more(conn: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    reads = count_job_reads(monkeypatch)
    await cancel_mid_wait(RqTaskDoor().wait(job_in(conn, JobStatus.STARTED), timeout=3), reads)


async def test_wait_returns_the_finished_result(conn: Any) -> None:
    assert await RqTaskDoor().wait(finished_job(conn, {"done": True}), timeout=5) == {"done": True}


async def test_wait_on_a_finished_job_whose_result_is_no_longer_retained_raises(conn: Any) -> None:
    job = finished_job_result_gone(conn)
    with pytest.raises(RuntimeError, match=rf"^Job {job.id} finished, but its result is no longer retained\.$"):
        await RqTaskDoor().wait(job, timeout=5)


async def test_wait_on_a_failed_job_raises_with_the_stored_traceback(conn: Any) -> None:
    job = failed_job(conn, "Traceback ...\nValueError: boom")
    with pytest.raises(RuntimeError, match=rf"^Job {job.id} failed: Traceback ...\nValueError: boom$"):
        await RqTaskDoor().wait(job, timeout=5)


async def test_wait_on_a_vanished_job_raises(conn: Any) -> None:
    job = queued_job(conn)
    job.delete()
    with pytest.raises(RuntimeError, match=rf"^Job {job.id} not found\.$"):
        await RqTaskDoor().wait(job, timeout=5)


@pytest.mark.parametrize("status", [JobStatus.STOPPED, JobStatus.CANCELED])
async def test_wait_on_a_job_ended_without_a_result_raises_at_once_naming_its_status(
    conn: Any, status: JobStatus
) -> None:
    """A stopped or cancelled job has ended: the wait raises its status, never the wait timeout."""
    job = job_in(conn, status)
    with pytest.raises(RuntimeError, match=rf"^Job {job.id} did not complete \(status: {status.value}\)$"):
        await RqTaskDoor().wait(job, timeout=5)


async def test_wait_running_out_on_an_unfinished_job_raises_the_wait_timeout(conn: Any) -> None:
    job = job_in(conn, JobStatus.STARTED)
    with pytest.raises(TaskWaitTimeoutError, match=rf"^job {job.id} still started after 0 seconds$"):
        await RqTaskDoor().wait(job, timeout=0)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> Iterator[fakeredis.FakeStrictRedis]:
    """An in-memory Redis the door enqueues into, under the default settings queue."""
    monkeypatch.delenv("RQ_QUEUE_NAME", raising=False)
    reset_all_settings()
    conn = fakeredis.FakeStrictRedis(server=fakeredis.FakeServer())
    monkeypatch.setattr(task_door, "client_ctx", make_client_ctx(conn))
    try:
        yield conn
    finally:
        reset_all_settings()


async def test_submit_enqueues_the_tool_execution_job_with_its_arguments(redis: Any) -> None:
    job = await RqTaskDoor().submit((1,), {"backend_tool_name": "t", "x": 2}, {}, None)

    stored = Job.fetch(job.id, connection=redis)
    assert stored.func is tool_execution
    assert stored.args == (1,)
    assert stored.kwargs == {"backend_tool_name": "t", "x": 2}
    assert RqTaskDoor().task_id(job) == job.id


async def test_a_tool_argument_named_like_an_rq_job_option_stays_a_tool_argument(redis: Any) -> None:
    job = await RqTaskDoor().submit((), {"backend_tool_name": "t", "ttl": 7, "description": "d"}, {}, None)

    assert Job.fetch(job.id, connection=redis).kwargs == {"backend_tool_name": "t", "ttl": 7, "description": "d"}


async def test_expires_becomes_the_jobs_ttl(redis: Any) -> None:
    job = await RqTaskDoor().submit((), {"backend_tool_name": "t"}, {"expires": 90.5}, None)

    assert Job.fetch(job.id, connection=redis).ttl == 90


async def test_a_callback_is_a_callback_job_depending_on_the_job(redis: Any) -> None:
    callback = CallbackSchema(tool="next", carried_kwargs={WORKER_SECRET_CAPABILITY_ARG: False})

    job = await RqTaskDoor().submit((), {"backend_tool_name": "t"}, {}, callback)

    [callback_id] = TaskBudgetQueue("default", connection=redis).deferred_job_registry.get_job_ids()
    follow_up = Job.fetch(callback_id, connection=redis)
    assert follow_up.func is callback_job
    assert follow_up.args[0] == job.id
    assert follow_up.dependency_ids == [job.id]
