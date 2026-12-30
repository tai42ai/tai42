"""The run of a dispatched backend job: detached, bounded and admitted.

A worker executes a dequeued job with no live caller holding a connection, so the job is a
detached run (:mod:`tai42_kit.utils.detached_util`: the turn budget does not apply); it runs
under the backend's job budget (``task_timeout``, the limit every backend binds its worker's
job limit to), so it is a bounded run that is cut ahead of that budget, may handle the cut as
its own failure until the budget ends, and, at its exit, runs the work it owes
(:mod:`tai42_kit.utils.run_bound`); and it is admitted through the app's
``admitted_job`` door, so a job running on the serving loop is counted as the live serving
generation's work, which a reload's retire drains before it closes that generation's loop-bound
resources. :func:`dispatched_job` is the one place that sets and resets these facts.
:func:`run_dispatched_tool` is every backend's job body: it runs the job's tool inside
:func:`dispatched_job`.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from tai42_contract.app import tai42_app

from tai42_kit.backend.follow_up import pop_followed_end, run_followed_end
from tai42_kit.backend.settings import BackendDispatchSettings
from tai42_kit.backend.worker_fire import backend_fire, pop_job_signals
from tai42_kit.utils.detached_util import mark_detached_run, reset_detached_run
from tai42_kit.utils.run_bound import bounded_run


@asynccontextmanager
async def dispatched_job(*, budget: float) -> AsyncIterator[None]:
    """Run the scope as a dispatched job's run: detached, bounded by ``budget`` seconds and admitted on the app.

    A job still running at the bound's cut is cancelled there and may fail with its own error
    until the budget ends; one that does not handle the cut raises ``TimeoutError``.
    The job is admitted for its body only; the work its bound owes runs at the bound's exit,
    after the admission ended.
    """
    detached_token = mark_detached_run()
    try:
        async with bounded_run(budget):
            with tai42_app.lifecycle.admitted_job():
                yield
    finally:
        reset_detached_run(detached_token)


async def run_dispatched_tool(kwargs: dict[str, Any], *, job_id: str, settings: BackendDispatchSettings) -> Any:
    """Run the tool a dequeued job names, with the job's kwargs, as a dispatched job bounded by its budget.

    ``job_id`` is the backend's id of the job being run: the same on every run of one job, another
    for every other job. ``settings`` are the backend's dispatch settings: the job runs under their
    ``task_timeout``, cut ahead of it as :func:`dispatched_job` says. Pops the tool name from
    ``kwargs[settings.tool_name_arg]``; a job without it raises ``KeyError``. The job's door signals
    are popped too, and the tool runs through :func:`~tai42_kit.backend.worker_fire.backend_fire`,
    which binds the job's identity; a park comes back as the re-park sentinel it returns. The job that
    carries the end of a paused run runs that run's callback instead
    (:func:`~tai42_kit.backend.follow_up.run_followed_end`).
    """
    tool_name = kwargs.pop(settings.tool_name_arg)
    end = pop_followed_end(kwargs)
    signals = pop_job_signals(kwargs)
    async with dispatched_job(budget=settings.task_timeout):
        if end is not None:
            return await run_followed_end(end)
        return await backend_fire(tool_name, kwargs, signals, job_id=job_id)
