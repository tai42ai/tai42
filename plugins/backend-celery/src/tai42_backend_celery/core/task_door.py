"""The Celery task door: a dispatched tool queued as a ``tool_execution`` task.

The task options map onto ``apply_async``'s own keywords of the same names (``eta`` a datetime,
``countdown`` and ``expires`` seconds), ``queue`` (a label) onto
``<CELERY_QUEUE_NAME>.<label>``; a callback becomes a ``link`` signature running
``callback_task`` on the task's result, on the task's own queue.

A worker holds a timed task unacknowledged until its time. A Redis broker delivers a task left
unacknowledged for its visibility timeout again, so one held that long would run more than once: it
waits in the schedule store instead, and the beat sends it at its time
(:mod:`~tai42_backend_celery.core.held_jobs`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from celery.canvas import Signature
from celery.exceptions import TimeoutError as CeleryTimeoutError
from celery.exceptions import WorkerLostError
from celery.result import AsyncResult
from tai42_contract.backend import CallbackSchema, TaskRunCutError, TaskWaitTimeoutError
from tai42_kit.backend import derived_queue

from tai42_backend_celery.core import held_jobs
from tai42_backend_celery.core.app import celery_app
from tai42_backend_celery.core.result_release import released
from tai42_backend_celery.core.result_waits import wait_off_loop
from tai42_backend_celery.core.settings import celery_settings
from tai42_backend_celery.core.shown_arguments import shown_arguments
from tai42_backend_celery.core.tasks import callback_task, tool_execution

#: Celery's own task options beyond the platform's set, each an ``apply_async`` keyword.
CELERY_TASK_OPTS: Mapping[str, Any] = {
    "priority": int | None,
    "retry": bool | None,
}


def send_tool_execution(args: tuple[Any, ...], kwargs: dict[str, Any], options: dict[str, Any]) -> str:
    """Send ``tool_execution`` and return the task's id."""
    with released(tool_execution.apply_async(args=args, kwargs=kwargs, **options)) as result:
        return result.id


def _held_until(options: Mapping[str, Any], now: datetime) -> datetime | None:
    """The due time of a task the broker would deliver again before it; ``None`` for every other task."""
    due = options.get("eta")
    if due is None and (countdown := options.get("countdown")) is not None:
        due = now + timedelta(seconds=countdown)
    if due is None:
        return None
    limit = held_jobs.visibility_timeout()
    return due if limit is not None and (due - now).total_seconds() >= limit else None


def _hold_tool_execution(
    args: tuple[Any, ...], kwargs: dict[str, Any], options: dict[str, Any], now: datetime, due: datetime
) -> str:
    """Hold ``tool_execution`` in the schedule store until ``due`` and return the task's id.

    An ``expires`` counts from ``now``, as it does for a task sent at once.
    """
    held_options = {name: value for name, value in options.items() if name not in ("eta", "countdown")}
    if (expires := options.get("expires")) is not None:
        held_options["expires"] = (now + timedelta(seconds=expires)).isoformat()
    return held_jobs.hold(due.timestamp(), args, kwargs, held_options)


def _await_result(task_id: str, timeout: float) -> Any:
    """Block on the task's result, read over the calling thread's own connection to the result backend."""
    with released(AsyncResult(task_id, app=celery_app)) as result:
        try:
            return result.get(timeout=timeout)
        except CeleryTimeoutError as exc:
            raise TaskWaitTimeoutError(f"task {task_id} still {result.status} after {timeout} seconds") from exc
        except WorkerLostError as exc:
            raise TaskRunCutError(f"task {task_id}: {exc}") from exc


class CeleryTaskDoor:
    """Queue a dispatched tool on Celery and wait on its result by its id, the door's handle on it."""

    @property
    def task_opts(self) -> Mapping[str, Any]:
        """Celery's own task options (:data:`CELERY_TASK_OPTS`)."""
        return CELERY_TASK_OPTS

    async def submit(
        self,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        options: dict[str, Any],
        callback: CallbackSchema | None,
    ) -> str:
        """Send ``tool_execution`` with the options as ``apply_async`` keywords; chain the callback by ``link``.

        A task due no sooner than a Redis broker's visibility timeout is held in the schedule store instead.
        The callback is sent to the task's own queue, so the worker serving the task's label runs it.
        A queue label outside the grammar raises ``ValueError`` before anything is sent. The send
        blocks on the broker, and the hold on the store, so each runs off the loop.
        """
        queue = derived_queue(celery_settings().queue_name, options.get("queue"))
        send_options = {**options, "queue": queue, **await shown_arguments(kwargs)}
        if callback is not None:
            send_options["link"] = Signature(callback_task, args=(callback,), options={"queue": queue}, app=celery_app)
        now = celery_app.now()
        if (due := _held_until(options, now)) is not None:
            return await asyncio.to_thread(_hold_tool_execution, args, kwargs, send_options, now, due)
        return await asyncio.to_thread(send_tool_execution, args, kwargs, send_options)

    def task_id(self, handle: str) -> str:
        """The Celery task id, which is the handle."""
        return handle

    async def wait(self, handle: str, timeout: float) -> Any:
        """Block off the loop on the task's result; the task's own exception propagates unwrapped.

        A run that failed with an outcome raises its ``RunTerminalFailed``, whole.
        """
        return await wait_off_loop(_await_result, handle, timeout)
