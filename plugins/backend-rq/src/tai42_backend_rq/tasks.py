"""The job functions RQ workers run.

``tool_execution`` is the generic job body every dispatching branch tool queues.
``callback_job`` chains a follow-up tool after a finished job (enqueued
``depends_on`` the primary job).
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any, cast

from rq.job import Job, get_current_job
from rq.results import Result
from tai42_kit.backend import CallbackSchema, callback_execution
from tai42_kit.backend.job_run import run_dispatched_tool
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import SyncRedisClient
from tai42_kit.utils.run_bound import bounded_run

from tai42_backend_rq.job_outcome import (
    JobEnded,
    JobFailed,
    JobFinished,
    JobNotFound,
    JobOutcome,
    JobResultGone,
    JobRunning,
    read_job_outcome,
)
from tai42_backend_rq.settings import rq_client_kwargs, rq_settings

if TYPE_CHECKING:
    from tai42_backend_rq.job_loop import LoopJob


def tool_execution(*args: Any, **kwargs: Any) -> Coroutine[Any, Any, Any]:  # noqa: ARG001 - rq calls a job with its args; a tool takes names only
    """The run of one app tool inside a worker job, as the coroutine rq's job runs.

    The target tool name arrives under the ``tool_name_arg`` kwarg (its absence raises). The job's
    id is read here, where rq calls the function with the job current, and carried as the job's
    identity; called outside a job it raises ``RuntimeError``. The loop the coroutine runs on, and
    the release of the kit's resources bound to it, are its job class's (:mod:`tai42_backend_rq.job_loop`).
    """
    job = get_current_job()
    if job is None:
        raise RuntimeError("tool_execution runs as an rq job, and no job is current")
    return run_dispatched_tool(kwargs, job_id=job.id, settings=rq_settings())


def callback_job(previous_job_id: str, callback: CallbackSchema) -> Coroutine[Any, Any, Any]:
    """Run ``callback`` against the finished primary job's result.

    Enqueued ``depends_on`` the primary job, so RQ runs it only once that job succeeded; the
    primary is read once. The read releases its result, kept for this job however long it waited:
    from then on it is kept as long as this worker keeps any job's (:func:`_read_and_release`). A primary
    that failed (carrying RQ's stored traceback text), is missing, ended without a result, is still
    running, or finished with its result no longer retained raises ``RuntimeError``, as does a broken
    callback: RQ records this job failed. The read and the callback together run under ``task_timeout``.

    This job is read here, where rq calls the function with it current; called outside a job it raises
    ``RuntimeError``. The loop the coroutine runs on, and the release of the kit's resources bound to it,
    are its job class's (:mod:`tai42_backend_rq.job_loop`).
    """
    job = get_current_job()
    if job is None:
        raise RuntimeError("callback_job runs as an rq job, and no job is current")
    return _run_callback(previous_job_id, callback, keep_for=cast("LoopJob", job).worker_result_ttl)


async def _run_callback(previous_job_id: str, callback: CallbackSchema, *, keep_for: int) -> Any:
    settings = rq_settings()
    async with bounded_run(settings.task_timeout):
        async with client_ctx(SyncRedisClient, **rq_client_kwargs()) as r:
            outcome = await asyncio.to_thread(_read_and_release, Job(previous_job_id, connection=r), keep_for)

        prefix = f"callback predecessor job {previous_job_id}"
        match outcome:
            case JobFinished(value=value):
                return await callback_execution(value, callback, settings=settings)
            case JobResultGone():
                raise RuntimeError(f"{prefix} finished, but its result is no longer retained")
            case JobFailed(reason=reason):
                raise RuntimeError(f"{prefix} failed: {reason}")
            case JobEnded(status=status):
                raise RuntimeError(f"{prefix} did not complete (status: {status.value})")
            case JobNotFound():
                raise RuntimeError(f"{prefix} not found")
            case JobRunning(status=status):
                raise RuntimeError(f"{prefix} is still {status.value}")


def _read_and_release(primary: Job, keep_for: int) -> JobOutcome:
    """Read ``primary`` once and, when it finished, keep it and its result ``keep_for`` seconds from now (blocking).

    ``keep_for`` reads as rq's result TTL does: ``0`` drops them at once, a negative one keeps them for good.
    """
    outcome = read_job_outcome(primary)
    if isinstance(outcome, JobFinished) and keep_for >= 0:
        with primary.connection.pipeline() as pipeline:
            primary.cleanup(keep_for, pipeline=pipeline, remove_from_queue=False)
            pipeline.expire(Result.get_key(primary.id), keep_for)
            if keep_for:
                primary.finished_job_registry.add(primary, keep_for, pipeline)
            pipeline.execute()
    return outcome
