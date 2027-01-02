"""Worker functions: the dispatched tool's job and the callback job chained onto it.

``tool_execution`` runs one tool by name and, when a callback schema rode along and the tool
succeeded, chains a ``callback_job`` over this job's result. Both run under the time limit
their worker was started with.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from arq.jobs import JobStatus
from tai42_kit.backend import CALLBACK_OPTION, CallbackSchema, callback_execution
from tai42_kit.backend.job_run import run_dispatched_tool
from tai42_kit.utils.run_bound import bounded_run

from tai42_backend_arq.jobs import assert_queued, job_handle
from tai42_backend_arq.scheduler import wait_job_result
from tai42_backend_arq.settings import ArqSettings, arq_settings

#: The key of arq's worker context holding the seconds the worker lets a job run.
JOB_TIMEOUT_KEY = "job_timeout"


def _job_settings(ctx: dict[str, Any]) -> ArqSettings:
    """The settings a job runs under: the current ones, their ``task_timeout`` its worker's own limit."""
    return arq_settings().model_copy(update={"task_timeout": ctx[JOB_TIMEOUT_KEY]})


async def callback_job(
    ctx: dict[str, Any],
    previous_job_id: str,
    callback: CallbackSchema | dict[str, Any],
) -> Any:
    """Wait for ``previous_job_id`` to complete, then run ``callback`` over its result.

    A predecessor that is missing raises ``RuntimeError``, one still unfinished at the settings'
    ``callback_timeout`` raises ``TimeoutError``, and one that failed raises its
    ``TaskFailedError``: arq records this callback a failed job in each case, as it does a
    failure of the callback's own execution. The wait and the callback together run under the
    worker's time limit.
    """
    # The schema crosses the queue as JSON, so it arrives as a plain mapping.
    if not isinstance(callback, CallbackSchema):
        callback = CallbackSchema.model_validate(callback)
    settings = _job_settings(ctx)
    # The wait for the predecessor spends the job's budget too, so the bound starts ahead of it.
    async with bounded_run(settings.task_timeout):
        result = await _predecessor_result(ctx["redis"], previous_job_id, settings.callback_timeout)
        return await callback_execution(result, callback, settings=settings)


async def _predecessor_result(redis: Any, previous_job_id: str, timeout: int) -> Any:
    """The result of the job a callback follows, once it completed, waited for ``timeout`` seconds at most."""
    job = await job_handle(redis, previous_job_id)
    start_time = time.time()

    while True:
        status = await job.status()
        if status == JobStatus.complete:
            break
        if status == JobStatus.not_found:
            raise RuntimeError(f"callback predecessor job {previous_job_id} not found")
        if (time.time() - start_time) > timeout:
            raise TimeoutError(
                f"callback predecessor job {previous_job_id} still {status.value} after {timeout} seconds"
            )
        await asyncio.sleep(0.1)

    return await wait_job_result(job)


async def tool_execution(ctx: dict[str, Any], kwargs: dict[str, Any], *args: Any) -> Any:  # noqa: ARG001 - the door queues a task's args with it; a tool takes names only
    """Run the tool ``kwargs`` names under ``tool_name_arg``, as the job ``ctx["job_id"]`` names.

    ``kwargs`` are the tool's inputs, one mapping, so an input may bear the name of any parameter
    of arq's. When ``callback_kwargs`` rode along and the tool succeeded, chain a callback job keyed to
    this job's id; a tool that raised chains nothing. A callback arq did not confirm as queued
    raises ``RuntimeError``, so the job fails instead of leaving its callback out unseen.
    """
    callback = kwargs.pop(CALLBACK_OPTION, None)
    result = await run_dispatched_tool(kwargs, job_id=ctx["job_id"], settings=_job_settings(ctx))
    if callback is not None:
        # The worker pool's default queue is this worker's queue: the job's own.
        chained = await ctx["redis"].enqueue_job("callback_job", ctx["job_id"], callback)
        assert_queued(chained, f"the callback of job {ctx['job_id']}")
    return result
