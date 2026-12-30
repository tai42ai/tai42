"""The RQ task door: a dispatched tool queued as a ``tool_execution`` job.

The task options map onto RQ's enqueue API: ``eta`` (a datetime) through ``enqueue_at``,
``countdown`` (seconds) through ``enqueue_in``, ``expires`` onto the job ``ttl`` (whole seconds),
and ``queue`` (a label) onto ``<RQ_QUEUE_NAME>.<label>``. A callback becomes a ``callback_job``
enqueued ``depends_on`` the job, whose result is kept until the callback has read it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from rq.job import Job
from tai42_contract.backend import CallbackSchema, TaskRunCutError, TaskWaitTimeoutError
from tai42_kit.backend import derived_queue
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import SyncRedisClient

from tai42_backend_rq.job_description import tool_job_description
from tai42_backend_rq.job_outcome import (
    JobEnded,
    JobFailed,
    JobFinished,
    JobNotFound,
    JobResultGone,
    JobRunning,
    wait_for_job_outcome,
)
from tai42_backend_rq.queue import TaskBudgetQueue
from tai42_backend_rq.settings import rq_client_kwargs, rq_settings
from tai42_backend_rq.tasks import callback_job, tool_execution

#: RQ's own task options beyond the platform's set: none.
RQ_TASK_OPTS: Mapping[str, Any] = {}


class RqTaskDoor:
    """Queue a dispatched tool on RQ and wait for its job's end."""

    @property
    def task_opts(self) -> Mapping[str, Any]:
        """RQ's own task options (:data:`RQ_TASK_OPTS`)."""
        return RQ_TASK_OPTS

    async def submit(
        self,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        options: dict[str, Any],
        callback: CallbackSchema | None,
    ) -> Job:
        """Enqueue ``tool_execution`` on the option's queue; a label outside the grammar raises first."""
        queue_name = derived_queue(rq_settings().queue_name, options.get("queue"))
        eta = options.get("eta")
        countdown = options.get("countdown")
        expires = options.get("expires")
        ttl = int(expires) if expires is not None else None
        # rq's -1 is no expiry; ``None`` leaves the result to the worker's own.
        result_ttl = None if callback is None else -1
        description = await tool_job_description(args, kwargs)

        async with client_ctx(SyncRedisClient, **rq_client_kwargs()) as r:
            queue = TaskBudgetQueue(queue_name, connection=r)

            def _enqueue() -> Job:
                # Explicit args=/kwargs= form: rq's *args/**kwargs form would consume a
                # tool parameter named like a job option (description/ttl/meta/...).
                if eta is not None:
                    job = queue.enqueue_at(
                        eta,
                        tool_execution,
                        args=args,
                        kwargs=kwargs,
                        ttl=ttl,
                        result_ttl=result_ttl,
                        description=description,
                    )
                elif countdown:
                    job = queue.enqueue_in(
                        timedelta(seconds=countdown),
                        tool_execution,
                        args=args,
                        kwargs=kwargs,
                        ttl=ttl,
                        result_ttl=result_ttl,
                        description=description,
                    )
                else:
                    job = queue.enqueue(
                        tool_execution,
                        args=args,
                        kwargs=kwargs,
                        ttl=ttl,
                        result_ttl=result_ttl,
                        description=description,
                    )
                if callback is not None:
                    queue.enqueue(callback_job, args=(job.id, callback), depends_on=job)
                return job

            # Enqueueing is a blocking Redis write; keep it off the event loop.
            return await asyncio.to_thread(_enqueue)

    def task_id(self, handle: Job) -> str:
        """The RQ job id."""
        return handle.id

    async def wait(self, handle: Job, timeout: float) -> Any:
        """Re-read the job until it ends; each read runs off the loop and a cancel stops the wait.

        A finished job returns its result. A job that vanished, failed, ended without a result, or
        finished with its result no longer retained raises ``RuntimeError``: a failure carries RQ's
        stored traceback text (the only failure detail the broker retains), and a stopped or
        cancelled job names its status. A run that failed with an outcome raises it as
        ``RunTerminalFailed``, from that ``RuntimeError``, and one whose worker died inside it raises
        :class:`TaskRunCutError`. Only a job still unfinished at ``timeout`` raises :class:`TaskWaitTimeoutError`.
        """
        match await wait_for_job_outcome(handle, timeout):
            case JobFinished(value=value):
                return value
            case JobResultGone():
                raise RuntimeError(f"Job {handle.id} finished, but its result is no longer retained.")
            case JobFailed(run_was_cut=True, reason=reason):
                raise TaskRunCutError(f"Job {handle.id} failed: {reason}")
            case JobFailed() as failed:
                raise failed.error(f"Job {handle.id}")
            case JobEnded(status=status):
                raise RuntimeError(f"Job {handle.id} did not complete (status: {status.value})")
            case JobNotFound():
                raise RuntimeError(f"Job {handle.id} not found.")
            case JobRunning(status=status):
                raise TaskWaitTimeoutError(f"job {handle.id} still {status.value} after {timeout} seconds")
