"""A job's outcome read through RQ's job API: each ending, a job RQ does not hold, and the wait to a deadline."""

from __future__ import annotations

import asyncio
import binascii
from collections.abc import Callable, Coroutine
from typing import Any

import fakeredis
import pytest
from rq import Queue, SimpleWorker
from rq.job import Job, JobStatus
from rq.results import Result
from tai42_contract.interactions import RunTerminalFailed
from tai42_contract.secrets import SecretValue

from tai42_backend_rq.job_loop import PrivateLoopJob
from tai42_backend_rq.job_outcome import (
    JobEnded,
    JobFailed,
    JobFinished,
    JobNotFound,
    JobResultGone,
    JobRunning,
    read_job_outcome,
    wait_for_job_outcome,
)
from tai42_backend_rq.settings import rq_settings
from tai42_backend_rq.task_door import RqTaskDoor
from tai42_backend_rq.tasks import tool_execution

from .conftest import (
    StubApp,
    backend_tools,
    count_job_reads,
    failed_job,
    finish,
    finished_job,
    finished_job_result_gone,
    job_in,
    queued_job,
)


@pytest.fixture
def conn() -> fakeredis.FakeRedis:
    return fakeredis.FakeRedis(server=fakeredis.FakeServer())


def test_a_finished_job_reads_its_return_value(conn: Any) -> None:
    job = finished_job(conn, {"answer": 42})
    assert read_job_outcome(Job(job.id, connection=conn)) == JobFinished({"answer": 42})


def test_a_job_run_more_than_once_reads_its_latest_run(conn: Any) -> None:
    """A job run again (rq's requeue of it) keeps its id, so its newest result is the one read."""
    job = finished_job(conn, "old")
    finish(job, "new")
    assert read_job_outcome(Job(job.id, connection=conn)) == JobFinished("new")


def test_a_finished_job_that_returned_nothing_reads_none(conn: Any) -> None:
    job = finished_job(conn, None)
    assert read_job_outcome(Job(job.id, connection=conn)) == JobFinished(None)


def test_a_finished_job_whose_result_is_no_longer_retained_says_so(conn: Any) -> None:
    job = finished_job_result_gone(conn)
    assert read_job_outcome(Job(job.id, connection=conn)) == JobResultGone()


def test_a_failed_job_reads_its_stored_traceback(conn: Any) -> None:
    job = failed_job(conn, "Traceback ...\nValueError: boom")
    assert read_job_outcome(Job(job.id, connection=conn)) == JobFailed("Traceback ...\nValueError: boom")


def test_a_failed_job_without_a_stored_traceback_says_so(conn: Any) -> None:
    job = job_in(conn, JobStatus.FAILED)
    assert read_job_outcome(Job(job.id, connection=conn)) == JobFailed("no failure details retained")


@pytest.mark.parametrize("status", [JobStatus.STOPPED, JobStatus.CANCELED])
async def test_a_stopped_or_cancelled_job_has_ended_without_waiting(conn: Any, status: JobStatus) -> None:
    job = job_in(conn, status)
    assert await wait_for_job_outcome(Job(job.id, connection=conn), 5) == JobEnded(status)


async def test_a_job_rq_does_not_hold_is_not_found(conn: Any) -> None:
    assert await wait_for_job_outcome(Job("missing", connection=conn), 5) == JobNotFound()


def test_a_single_read_of_a_running_job_gives_its_status(conn: Any) -> None:
    job = job_in(conn, JobStatus.STARTED)
    assert read_job_outcome(Job(job.id, connection=conn)) == JobRunning(JobStatus.STARTED)


async def test_a_job_still_running_at_the_deadline_gives_its_last_status(conn: Any) -> None:
    job = queued_job(conn)
    assert await wait_for_job_outcome(Job(job.id, connection=conn), 0) == JobRunning(JobStatus.QUEUED)


async def test_a_wait_without_a_timeout_reads_the_job_once(conn: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    reads = count_job_reads(monkeypatch)
    job = job_in(conn, JobStatus.STARTED)
    assert await wait_for_job_outcome(Job(job.id, connection=conn), None) == JobRunning(JobStatus.STARTED)
    assert reads == [job.id]


async def test_a_running_job_is_re_read_until_it_finishes(conn: Any) -> None:
    job = job_in(conn, JobStatus.STARTED)

    async def _finish_later() -> None:
        await asyncio.sleep(0.1)
        finish(job, "late")

    finisher = asyncio.create_task(_finish_later())
    assert await wait_for_job_outcome(Job(job.id, connection=conn), 5) == JobFinished("late")
    await finisher


def test_a_corrupt_stored_result_raises(conn: Any) -> None:
    job = job_in(conn, JobStatus.FINISHED)
    conn.xadd(Result.get_key(job.id), {"type": Result.Type.SUCCESSFUL.value, "return_value": b"!!!not-base64!!!"})
    with pytest.raises(binascii.Error):
        read_job_outcome(Job(job.id, connection=conn))


def returns_a_secret() -> dict[str, SecretValue]:
    """RQ job body: its return value refuses to be stored."""
    return {"token": SecretValue("shown-once")}


def test_a_job_whose_result_could_not_be_stored_reads_as_failed_and_its_follower_does_not_run(conn: Any) -> None:
    queue = Queue("q", connection=conn)
    job = queue.enqueue(returns_a_secret)
    follower = queue.enqueue("os.getpid", depends_on=job)

    SimpleWorker([queue], connection=conn, job_class=PrivateLoopJob).work(burst=True, with_scheduler=False)

    outcome = read_job_outcome(Job(job.id, connection=conn))
    assert isinstance(outcome, JobFailed)
    assert "SecretValue refuses serialization transport" in outcome.reason
    assert "shown-once" not in outcome.reason
    assert follower.get_status(refresh=True) == JobStatus.DEFERRED


def _work(conn: Any) -> None:
    queue = Queue(rq_settings().queue_name, connection=conn)
    SimpleWorker([queue], connection=conn, job_class=PrivateLoopJob).work(burst=True, with_scheduler=False)


def _failed_run(app: StubApp, conn: Any) -> Job:
    """A tool's job whose run failed with an outcome and a reply."""
    app.tools.run_error = RunTerminalFailed(
        {"status": "error", "code": 7}, reply="Try again tomorrow.", run_delivery_id="run-1"
    )
    job = Queue(rq_settings().queue_name, connection=conn).enqueue(tool_execution, kwargs={"backend_tool_name": "t"})
    _work(conn)
    return job


def _reads(job: Job) -> list[Callable[[], Coroutine[Any, Any, Any]]]:
    """The two reads of a job's end: the door's wait and the result tool."""
    return [
        lambda: RqTaskDoor().wait(Job(job.id, connection=job.connection), 5),
        lambda: backend_tools().backend_task_result(job.id),
    ]


def test_a_failed_run_is_read_back_with_its_outcome_and_its_reply(app: StubApp, rq_server: Any) -> None:
    job = _failed_run(app, rq_server)

    assert job.get_status(refresh=True) == JobStatus.FAILED
    for read in _reads(job):
        with pytest.raises(RunTerminalFailed) as raised:
            asyncio.run(read())
        assert raised.value.outcome == {"status": "error", "code": 7}
        assert raised.value.reply == "Try again tomorrow."
        assert raised.value.run_delivery_id == "run-1"
        assert f"{job.id} failed: Traceback" in str(raised.value.__cause__)


def test_a_failed_run_s_job_run_again_reads_as_its_new_failure(app: StubApp, rq_server: Any) -> None:
    job = _failed_run(app, rq_server)
    app.tools.run_error = ValueError("boom")
    job.requeue()
    _work(rq_server)

    for read in _reads(job):
        with pytest.raises(RuntimeError, match="ValueError: boom"):
            asyncio.run(read())
