"""The Celery task door: a dispatched tool queued as a ``tool_execution`` task.

The task options map onto ``apply_async``'s own keywords of the same names (``eta`` a datetime,
``countdown`` and ``expires`` seconds), ``queue`` (a label) onto
``<CELERY_QUEUE_NAME>.<label>``; a callback becomes a ``link`` signature running
``callback_task`` on the task's result, on the task's own queue.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from celery.exceptions import TimeoutError as CeleryTimeoutError
from celery.result import AsyncResult
from tai42_contract.backend import CallbackSchema, TaskWaitTimeoutError
from tai42_kit.backend import derived_queue

from tai42_backend_celery.core.app import celery_app
from tai42_backend_celery.core.result_release import released
from tai42_backend_celery.core.result_waits import wait_off_loop
from tai42_backend_celery.core.settings import celery_settings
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


def _await_result(task_id: str, timeout: float) -> Any:
    """Block on the task's result, read over the calling thread's own connection to the result backend."""
    with released(AsyncResult(task_id, app=celery_app)) as result:
        try:
            return result.get(timeout=timeout)
        except CeleryTimeoutError as exc:
            raise TaskWaitTimeoutError(f"task {task_id} still {result.status} after {timeout} seconds") from exc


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

        The callback is sent to the task's own queue, so the worker serving the task's label runs it.
        A queue label outside the grammar raises ``ValueError`` before anything is sent. The send
        blocks on the broker, so it runs off the loop.
        """
        queue = derived_queue(celery_settings().queue_name, options.get("queue"))
        send_options = {**options, "queue": queue}
        if callback is not None:
            send_options["link"] = callback_task.s(callback).set(queue=queue)
        return await asyncio.to_thread(send_tool_execution, args, kwargs, send_options)

    def task_id(self, handle: str) -> str:
        """The Celery task id, which is the handle."""
        return handle

    async def wait(self, handle: str, timeout: float) -> Any:
        """Block off the loop on the task's result; the task's own exception propagates unwrapped."""
        return await wait_off_loop(_await_result, handle, timeout)
