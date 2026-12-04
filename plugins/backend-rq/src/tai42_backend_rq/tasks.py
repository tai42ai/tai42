"""The job functions RQ workers run.

``tool_execution`` is the generic job body every dispatching branch tool queues.
``callback_job`` chains a follow-up tool after a finished job (enqueued
``depends_on`` the primary job).
"""

from __future__ import annotations

from typing import Any

from tai42_kit.backend import CallbackSchema, callback_execution
from tai42_kit.backend.job_run import run_dispatched_tool

from tai42_backend_rq.job_status import ended_result, wait_job_end
from tai42_backend_rq.settings import rq_settings


async def tool_execution(*args: Any, **kwargs: Any) -> Any:
    """Run one app tool inside a worker job.

    The target tool name arrives under the ``tool_name_arg`` kwarg (its absence raises). The loop
    the job runs on, and the release of the kit's resources bound to it, are its job class's
    (:mod:`tai42_backend_rq.job_loop`).
    """
    return await run_dispatched_tool(kwargs, settings=rq_settings())


async def callback_job(previous_job_id: str, callback: CallbackSchema) -> Any:
    """Run ``callback`` against the finished primary job's result.

    Enqueued ``depends_on`` the primary job, so RQ runs it only once that job succeeded. A
    primary found failed (carrying RQ's stored traceback text), unfinished, gone, or finished with
    its result no longer held raises ``RuntimeError``, as does a broken callback: RQ records this
    job failed. The loop the job runs on, and the release of the kit's resources bound to it, are
    its job class's (:mod:`tai42_backend_rq.job_loop`).
    """
    end = await wait_job_end(previous_job_id, None)
    if not end.ready:
        raise RuntimeError(f"callback predecessor job {previous_job_id} is still {end.status}")
    return await callback_execution(ended_result(end), callback, settings=rq_settings())
