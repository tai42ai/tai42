"""The arq task door: the task options mapped onto arq's enqueue API, and the wait on a job."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from arq.constants import retry_key_prefix
from arq.jobs import Job, JobStatus
from tai42_contract.backend import CallbackSchema, TaskRunCutError, TaskWaitTimeoutError
from tai42_contract.interactions import RunTerminalFailed

from tai42_backend_arq import task_door
from tai42_backend_arq.settings import TaskFailedError
from tai42_backend_arq.task_door import ArqJobRef, ArqTaskDoor

from .conftest import SETTINGS_QUEUE, StubApp, backend_tools, built_worker, submit_job


class _RecordingArq:
    """Records each enqueue and answers with a job, or with ``None`` as arq does for a taken id."""

    def __init__(self, *, refuse: bool = False) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self._refuse = refuse

    async def sadd(self, *args: Any) -> None:
        pass

    async def enqueue_job(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        if self._refuse:
            return None

        class _Job:
            job_id = "job-1"

        return _Job()


@pytest.fixture
def arq(bind_pool: Any) -> _RecordingArq:
    fake = _RecordingArq()
    bind_pool(fake)
    return fake


async def test_submit_enqueues_tool_execution_with_the_tool_kwargs(arq: _RecordingArq) -> None:
    ref = await ArqTaskDoor().submit(("a",), {"text": "hi"}, {}, None)

    assert ref == ArqJobRef(job_id="job-1", queue_name="arq:queue")
    assert arq.calls == [(("tool_execution", {"text": "hi"}, "a"), {"_queue_name": "arq:queue"})]


async def _tool_with_arqs_names(function: str, ctx: str) -> str:
    raise NotImplementedError


# arq's own ``Worker.close`` closes its pool through redis-py's deprecated ``close``.
@pytest.mark.filterwarnings("ignore:Call to deprecated close:DeprecationWarning")
async def test_a_background_tool_gets_its_inputs_named_as_arqs_own_arguments(
    stub_app: StubApp, queue: Any, bind_pool: Any
) -> None:
    bind_pool(queue)
    stub_app.tools.reply.return_value = "done"
    _kind, async_task = stub_app.extensions.registered["async_task"]
    branch = async_task(_tool_with_arqs_names, "named", "doc")

    job_id = (await branch(function="f", ctx="c"))["task_id"]
    async with built_worker("--burst") as runtime:
        await asyncio.wait_for(runtime.run_on_loop(), 5)

    stub_app.tools.reply.assert_awaited_once_with("named", {"function": "f", "ctx": "c"})
    assert await backend_tools().backend_task_result(job_id) == "done"


async def test_countdown_becomes_defer_by(arq: _RecordingArq) -> None:
    await ArqTaskDoor().submit((), {}, {"countdown": 30}, None)

    [(_args, kwargs)] = arq.calls
    assert kwargs["_defer_by"] == 30


async def test_eta_becomes_defer_until(arq: _RecordingArq) -> None:
    eta = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
    await ArqTaskDoor().submit((), {}, {"eta": eta}, None)

    [(_args, kwargs)] = arq.calls
    assert kwargs["_defer_until"] == eta
    assert "_defer_by" not in kwargs


async def _status_and_key_life(redis: Any, ref: ArqJobRef) -> tuple[JobStatus, timedelta]:
    """The queued job's arq status and how long its job key still lives."""
    status = await Job(ref.job_id, redis, _queue_name=ref.queue_name).status()
    return status, timedelta(milliseconds=await redis.pttl(f"arq:job:{ref.job_id}"))


@pytest.mark.parametrize("past", [timedelta(hours=1), timedelta(hours=30)])
async def test_a_past_eta_is_queued_to_run_at_once(arq_redis: Any, past: timedelta) -> None:
    ref = await submit_job(eta=datetime.now(UTC) - past)

    status, life = await _status_and_key_life(arq_redis, ref)
    assert status is JobStatus.queued
    assert timedelta(hours=23) < life <= timedelta(hours=24)


@pytest.mark.parametrize("countdown", [0.0, -5.0, -30 * 3600.0])
async def test_a_countdown_not_above_zero_is_queued_to_run_at_once(arq_redis: Any, countdown: float) -> None:
    ref = await submit_job(countdown=countdown)

    status, life = await _status_and_key_life(arq_redis, ref)
    assert status is JobStatus.queued
    assert timedelta(hours=23) < life <= timedelta(hours=24)


async def test_an_eta_ahead_is_deferred(arq_redis: Any) -> None:
    ref = await submit_job(eta=datetime.now(UTC) + timedelta(hours=1))

    status, _life = await _status_and_key_life(arq_redis, ref)
    assert status is JobStatus.deferred


async def test_expires_becomes_expires_in_seconds(arq: _RecordingArq) -> None:
    await ArqTaskDoor().submit((), {}, {"expires": 90.5}, None)

    [(_args, kwargs)] = arq.calls
    assert kwargs["_expires"] == 90.5


async def test_a_callback_rides_as_the_jobs_callback_kwargs(arq: _RecordingArq) -> None:
    callback = CallbackSchema(tool="next")
    await ArqTaskDoor().submit((), {"text": "hi"}, {}, callback)

    [((_function, job_kwargs), _opts)] = arq.calls
    assert job_kwargs["callback_kwargs"] is callback
    assert job_kwargs["text"] == "hi"


async def test_an_enqueue_arq_did_not_confirm_raises(bind_pool: Any) -> None:
    bind_pool(_RecordingArq(refuse=True))

    with pytest.raises(RuntimeError, match="arq did not confirm that the job on queue 'arq:queue' was queued"):
        await ArqTaskDoor().submit((), {}, {}, None)


async def test_a_labelled_submit_waits_out_as_the_wait_timeout(arq_redis: Any) -> None:
    door = ArqTaskDoor()
    ref = await door.submit((), {"backend_tool_name": "t"}, {"queue": "gpu"}, None)

    assert ref.queue_name == f"{SETTINGS_QUEUE}.gpu"
    with pytest.raises(TaskWaitTimeoutError, match=f"^job {ref.job_id} still unfinished after 0.2 seconds$"):
        await door.wait(ref, 0.2)


class _StoredJob:
    """A job whose result replays ``outcome``: a value, or a stored failure raised."""

    def __init__(self, outcome: Any) -> None:
        self._outcome = outcome

    async def result(self, timeout: float | None = None) -> Any:
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome


def _bind_stored(monkeypatch: pytest.MonkeyPatch, bind_pool: Any, outcome: Any) -> None:
    class _Redis:
        job_deserializer = None

    bind_pool(_Redis())
    monkeypatch.setattr(task_door, "Job", lambda job_id, redis, **_: _StoredJob(outcome))


async def test_wait_returns_the_jobs_result(monkeypatch: pytest.MonkeyPatch, bind_pool: Any) -> None:
    _bind_stored(monkeypatch, bind_pool, {"ok": True})

    assert await ArqTaskDoor().wait(ArqJobRef("job-1", "arq:queue"), 5) == {"ok": True}


async def test_wait_raises_a_failed_jobs_revived_failure(monkeypatch: pytest.MonkeyPatch, bind_pool: Any) -> None:
    _bind_stored(monkeypatch, bind_pool, TaskFailedError("ValueError", "ValueError('boom')", None))

    with pytest.raises(TaskFailedError, match=r"ValueError\('boom'\)"):
        await ArqTaskDoor().wait(ArqJobRef("job-1", "arq:queue"), 5)


async def test_wait_raises_an_aborted_job_as_a_failure_not_a_cancellation(
    monkeypatch: pytest.MonkeyPatch, bind_pool: Any
) -> None:
    """An aborted job replays its stored abort as a revived ``CancelledError``; a raw one escaping
    the wait would read as a cancellation of the caller."""
    _bind_stored(monkeypatch, bind_pool, asyncio.CancelledError("CancelledError()"))

    with pytest.raises(TaskFailedError, match=r"CancelledError\(\)"):
        await ArqTaskDoor().wait(ArqJobRef("job-1", "arq:queue"), 5)


# arq's own ``Worker.close`` closes its pool through redis-py's deprecated ``close``.
@pytest.mark.filterwarnings("ignore:Call to deprecated close:DeprecationWarning")
async def test_a_failed_run_is_read_back_with_its_outcome_and_its_reply(
    stub_app: StubApp, queue: Any, bind_pool: Any
) -> None:
    bind_pool(queue)
    stub_app.tools.reply.side_effect = RunTerminalFailed(
        {"status": "error", "code": 7}, reply="Try again tomorrow.", run_delivery_id="run-1"
    )
    ref = await submit_job()
    async with built_worker("--burst") as runtime:
        await asyncio.wait_for(runtime.run_on_loop(), 5)

    for read in (ArqTaskDoor().wait(ref, 5), backend_tools().backend_task_result(ref.job_id)):
        with pytest.raises(RunTerminalFailed) as raised:
            await read
        assert raised.value.outcome == {"status": "error", "code": 7}
        assert raised.value.reply == "Try again tomorrow."
        assert raised.value.run_delivery_id == "run-1"
        assert isinstance(raised.value.__cause__, TaskFailedError)
    # The job is failed, and listed with the error it raised.
    assert await backend_tools().backend_list_failed_tasks() == [
        {"task_id": ref.job_id, "error": "RunTerminalFailed('run reached a terminal to deliver FAILED')"}
    ]


# arq's own ``Worker.close`` closes its pool through redis-py's deprecated ``close``.
@pytest.mark.filterwarnings("ignore:Call to deprecated close:DeprecationWarning")
async def test_a_job_whose_worker_died_inside_it_is_told_as_a_cut_run(
    stub_app: StubApp, queue: Any, bind_pool: Any
) -> None:
    bind_pool(queue)
    ref = await submit_job()
    # What a worker that died inside the job leaves: the pickup it counted, the job still queued.
    await queue.incr(retry_key_prefix + ref.job_id)
    async with built_worker("--burst") as runtime:
        await asyncio.wait_for(runtime.run_on_loop(), 5)

    with pytest.raises(TaskRunCutError, match=rf"^job {ref.job_id}: the run was cut ") as raised:
        await ArqTaskDoor().wait(ref, 5)
    assert isinstance(raised.value.__cause__, TaskFailedError)
    stub_app.tools.reply.assert_not_awaited()
