"""The RQ task door: the task options mapped onto RQ's enqueue API, and the wait on a job."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import fakeredis
import pytest
from rq.job import Job, JobStatus
from rq.registry import StartedJobRegistry
from tai42_contract.backend import TaskRunCutError, TaskWaitTimeoutError
from tai42_kit.backend import CallbackSchema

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


async def test_a_job_whose_work_horse_died_inside_it_is_told_as_a_cut_run(conn: Any) -> None:
    job = failed_job(conn, "Work-horse terminated unexpectedly; waitpid returned 9 (signal 9); ")
    with pytest.raises(TaskRunCutError, match=rf"^Job {job.id} failed: Work-horse terminated unexpectedly; "):
        await RqTaskDoor().wait(job, timeout=5)


async def test_a_job_whose_whole_worker_died_inside_it_is_told_as_a_cut_run(conn: Any) -> None:
    job = job_in(conn, JobStatus.STARTED)
    registry = StartedJobRegistry(job.origin, connection=conn)
    # What a worker that died inside the job leaves: its execution, whose heartbeat ran out.
    conn.zadd(registry.key, {f"{job.id}:execution": 1})
    registry.cleanup()
    with pytest.raises(TaskRunCutError, match=rf"^Job {job.id} failed: Moved to FailedJobRegistry, "):
        await RqTaskDoor().wait(job, timeout=5)


async def test_a_tool_s_own_failure_that_quotes_a_cut_run_is_no_cut_run(conn: Any) -> None:
    job = failed_job(conn, "Traceback ...\nRuntimeError: Work-horse terminated unexpectedly; ")
    with pytest.raises(RuntimeError) as raised:
        await RqTaskDoor().wait(job, timeout=5)
    assert not isinstance(raised.value, TaskRunCutError)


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
    callback = CallbackSchema(tool="next")

    job = await RqTaskDoor().submit((), {"backend_tool_name": "t"}, {}, callback)

    [callback_id] = TaskBudgetQueue("default", connection=redis).deferred_job_registry.get_job_ids()
    follow_up = Job.fetch(callback_id, connection=redis)
    assert follow_up.func is callback_job
    assert follow_up.args[0] == job.id
    assert follow_up.dependency_ids == [job.id]
    # The callback reads the job's result back, however long it waits for a worker.
    assert Job.fetch(job.id, connection=redis).result_ttl == -1


@pytest.mark.parametrize("options", [{}, {"countdown": 5.0}, {"eta": datetime(2030, 1, 1, tzinfo=UTC)}])
async def test_a_job_with_no_callback_keeps_its_result_as_long_as_its_worker_says(
    redis: Any, options: dict[str, Any]
) -> None:
    job = await RqTaskDoor().submit((), {"backend_tool_name": "t"}, options, None)

    assert Job.fetch(job.id, connection=redis).result_ttl is None


@pytest.mark.parametrize("options", [{"countdown": 5.0}, {"eta": datetime(2030, 1, 1, tzinfo=UTC)}])
async def test_a_deferred_job_with_a_callback_keeps_its_result_for_it(redis: Any, options: dict[str, Any]) -> None:
    job = await RqTaskDoor().submit((), {"backend_tool_name": "t"}, options, CallbackSchema(tool="next"))

    assert Job.fetch(job.id, connection=redis).result_ttl == -1
