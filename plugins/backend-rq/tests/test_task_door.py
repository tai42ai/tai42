"""The RQ task door: the task options mapped onto RQ's enqueue API, and the wait on a job."""

from __future__ import annotations

import base64
import pickle
import zlib
from collections.abc import Iterator
from typing import Any

import fakeredis
import pytest
from rq.job import Job, JobStatus
from tai42_contract.backend import TaskWaitTimeoutError
from tai42_kit.backend import CallbackSchema
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.settings import reset_all_settings

from tai42_backend_rq import task_door
from tai42_backend_rq.queue import TaskBudgetQueue
from tai42_backend_rq.settings import rq_settings
from tai42_backend_rq.task_door import RqTaskDoor
from tai42_backend_rq.tasks import callback_job, tool_execution

from .conftest import FakeAsyncRedis, _patch_redis


def _door_job(job_id: str = "job-1") -> Job:
    """A handle the door waits on, carrying only the job id the wait reads."""
    return Job(job_id, connection=fakeredis.FakeStrictRedis())


def _job_redis(status: JobStatus | None, *, stream: list[Any] | None = None, job_id: str = "job-1") -> FakeAsyncRedis:
    """A Redis holding the job's hash at ``status`` (none for ``None``) and its result stream."""
    settings = rq_settings()
    hashes = {} if status is None else {settings.rq_job_key(job_id): {"status": status.encode()}}
    streams = {} if stream is None else {settings.rq_result_key(job_id): stream}
    return FakeAsyncRedis(hashes=hashes, streams=streams)


def _returned(value: Any) -> list[Any]:
    return [(b"0-1", {b"return_value": base64.b64encode(pickle.dumps(value))})]


async def test_wait_returns_finished_result(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_redis(monkeypatch, _job_redis(JobStatus.FINISHED, stream=_returned({"done": True})))
    assert await RqTaskDoor().wait(_door_job(), timeout=5) == {"done": True}


async def test_wait_polls_until_finished(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _job_redis(JobStatus.STARTED, stream=_returned("late"))
    statuses = iter([JobStatus.STARTED.encode(), JobStatus.FINISHED.encode()])

    async def hget(key: str, field: str) -> bytes:
        return next(statuses)

    redis.hget = hget  # type: ignore[method-assign]
    _patch_redis(monkeypatch, redis)
    assert await RqTaskDoor().wait(_door_job(), timeout=5) == "late"


async def test_wait_failed_job_raises_with_the_stored_exc_string(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed job's persisted traceback text is what the raised error carries."""
    exc_string = base64.b64encode(zlib.compress(b"Traceback ...\nValueError: boom"))
    _patch_redis(monkeypatch, _job_redis(JobStatus.FAILED, stream=[(b"0-1", {b"exc_string": exc_string})]))
    with pytest.raises(RuntimeError, match=r"^Task job-1 failed: Traceback \.\.\.\nValueError: boom$"):
        await RqTaskDoor().wait(_door_job(), timeout=5)


async def test_wait_on_a_finished_job_whose_result_is_no_longer_held_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """A finished job with no result entry left has no result to return: the wait raises, never replies the text."""
    _patch_redis(monkeypatch, _job_redis(JobStatus.FINISHED))
    with pytest.raises(RuntimeError, match=r"^No result found for task job-1 in stream "):
        await RqTaskDoor().wait(_door_job(), timeout=5)


async def test_wait_raises_on_vanished_job(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_redis(monkeypatch, _job_redis(None))
    with pytest.raises(RuntimeError, match=r"^Task job-1 not found$"):
        await RqTaskDoor().wait(_door_job(), timeout=5)


@pytest.mark.parametrize("status", [JobStatus.STOPPED, JobStatus.CANCELED])
async def test_wait_on_a_job_ended_without_a_result_raises_at_once_naming_its_status(
    monkeypatch: pytest.MonkeyPatch, status: JobStatus
) -> None:
    """A stopped or cancelled job has ended: the wait raises its status, never the wait timeout."""
    _patch_redis(monkeypatch, _job_redis(status))
    with pytest.raises(RuntimeError, match=rf"^Task job-1 did not complete \(status: {status.value}\)$"):
        await RqTaskDoor().wait(_door_job(), timeout=2)


async def test_wait_running_out_on_an_unfinished_job_raises_the_wait_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_redis(monkeypatch, _job_redis(JobStatus.STARTED))
    with pytest.raises(TaskWaitTimeoutError, match="job job-1 still started after 0 seconds"):
        await RqTaskDoor().wait(_door_job(), timeout=0)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> Iterator[fakeredis.FakeStrictRedis]:
    """An in-memory Redis the door enqueues into, under the default settings queue."""
    monkeypatch.delenv("RQ_QUEUE_NAME", raising=False)
    reset_all_settings()
    conn = fakeredis.FakeStrictRedis(server=fakeredis.FakeServer())
    monkeypatch.setattr(task_door, "client_ctx", client_ctx_yielding(conn))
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
    job = await RqTaskDoor().submit((), {"backend_tool_name": "t"}, {"expires": "90.5"}, None)

    assert Job.fetch(job.id, connection=redis).ttl == 90


async def test_a_callback_is_a_callback_job_depending_on_the_job(redis: Any) -> None:
    callback = CallbackSchema(tool="next")

    job = await RqTaskDoor().submit((), {"backend_tool_name": "t"}, {}, callback)

    [callback_id] = TaskBudgetQueue("default", connection=redis).deferred_job_registry.get_job_ids()
    follow_up = Job.fetch(callback_id, connection=redis)
    assert follow_up.func is callback_job
    assert follow_up.args[0] == job.id
    assert follow_up.dependency_ids == [job.id]
