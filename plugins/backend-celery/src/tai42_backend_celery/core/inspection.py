"""The Celery worker inspection: Celery's control ``inspect`` API and ``AsyncResult``.

Each worker view broadcasts one ``inspect`` call and replies Celery's own shape, a mapping of
worker name to that worker's answer, in worker name order, the arguments of a task shown as a record
of its job shows them, except the scheduled tasks view, which keys each held task by its id and adds
the ones the schedule store holds; with no worker answering a worker view is ``{}``. A cancel of a
task that has not ended takes it out of the schedule store, broadcasts one revoke and replies from
the workers' answers to it and the task's state. Every broadcast waits for answers for
:data:`REPLY_SECONDS`. The calls block, so each runs on a thread.
Celery keeps no queryable index of failed tasks, so ``failed_tasks`` keeps the base's refusal.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from typing import Any

from celery.app.control import Inspect
from celery.exceptions import TimeoutError as CeleryTimeoutError
from celery.result import AsyncResult
from tai42_kit.backend import BackendInspection, UnsupportedBackendTool, recorded_job_kwargs

from tai42_backend_celery.core import held_jobs
from tai42_backend_celery.core.app import celery_app
from tai42_backend_celery.core.result_release import released
from tai42_backend_celery.core.result_waits import wait_off_loop
from tai42_backend_celery.core.settings import celery_settings

#: How long a broadcast to the workers waits for their answers: Celery's own default for ``inspect``.
REPLY_SECONDS = 1.0

# The states in which a task has ended. REVOKED is not one: a worker stores it the moment it hears
# a revoke, while the task may still run or still be reserved.
_ENDED = frozenset({"SUCCESS", "FAILURE"})


def _inspect(worker_name: str | None) -> Inspect:
    return celery_app.control.inspect([worker_name] if worker_name is not None else None, timeout=REPLY_SECONDS)


async def _replies(worker_name: str | None, view: Callable[[Inspect], dict[str, Any] | None]) -> dict[str, Any]:
    """Each worker's answer to ``view``, by worker name: Celery gathers them in the order they arrive."""
    answers = await asyncio.to_thread(lambda: view(_inspect(worker_name)))
    return dict(sorted((answers or {}).items()))


async def _listed(answer: Any) -> Any:
    """A worker's task list, each task's keyword arguments as a record of the job shows them.

    It is in id order: Celery reads it from a set. The error a failed command replies is kept.
    """
    if not isinstance(answer, list):
        return answer
    name_arg = celery_settings().tool_name_arg
    return [
        {**task, "kwargs": await recorded_job_kwargs(task["kwargs"], name_arg)}
        for task in sorted(answer, key=lambda task: task["id"])
    ]


def _due_ts(task_id: str, eta: str | None) -> float:
    """The POSIX timestamp of a held task's ``eta``, the timezone-aware ISO-8601 text a worker replies."""
    if eta is None:
        raise ValueError(f"Task {task_id} is held for later with no eta")
    return datetime.fromisoformat(eta).timestamp()


def _state(task_id: str) -> str:
    """The result backend's state of the task, read afresh.

    An AsyncResult caches a ready state, and REVOKED is ready while the task may still run.
    """
    with released(AsyncResult(task_id, app=celery_app)) as result:
        return result.state


def _revoke(label: str, task_id: str, terminate: bool) -> str:
    """Revoke ``task_id`` unless it has ended, awaiting the workers' answers, and reply what they did.

    A task still waiting in the schedule store is removed there and never sent, so it is revoked
    whatever the workers answer; they hear the revoke all the same, and store the task's state.
    Each answering worker says it flagged the task revoked, ended it (``terminate: <id>``), runs
    no such task (``terminate: tasks unknown``), or could not end it (an ``error``, from a pool
    that cannot end a running task), which is raised as a refusal naming the backend by its
    ``label``. The answers come from the workers that heard the revoke within
    :data:`REPLY_SECONDS`, never from all workers, so a stop is confirmed only by the worker that
    ended the task; otherwise the task's state says whether it ended meanwhile or the stop is not
    confirmed.
    """
    state = _state(task_id)
    if state in _ENDED:
        return f"Task {task_id} cannot be canceled (status: {state})"
    never_sent = held_jobs.unhold(task_id)
    answers = [
        (worker, answer)
        for replies in celery_app.control.revoke(task_id, terminate=terminate, reply=True, timeout=REPLY_SECONDS)
        for worker, answer in replies.items()
    ]
    if never_sent:
        return f"Task {task_id} revoked"
    for worker, answer in answers:
        if "error" in answer:
            raise UnsupportedBackendTool(
                label,
                f"backend_cancel_task with terminate on worker {worker!r}, "
                f"whose pool cannot end a running task: {answer['error']}; "
                "the task is revoked and runs to its end",
            )
    if not terminate:
        if answers:
            return f"Task {task_id} revoked"
        return f"Task {task_id} revoke requested but not confirmed (status: {_state(task_id)})"
    if any(answer.get("ok") == f"terminate: {task_id}" for _worker, answer in answers):
        return f"Task {task_id} revoked and stopped"
    state = _state(task_id)
    if state in _ENDED:
        return f"Task {task_id} cannot be stopped (status: {state})"
    return f"Task {task_id} stop requested but not confirmed (status: {state})"


def _read_result(task_id: str, timeout: float | None) -> tuple[bool, str, Any]:
    """The task's ``(ready, status, value)``, waiting for it up to ``timeout`` seconds, not at all for none or zero.

    Celery reads a wait of zero seconds as one with no limit, and refuses a ``get`` inside a job
    even of a finished task, so a read that does not wait takes the stored result itself.
    """
    with released(AsyncResult(task_id, app=celery_app)) as result:
        if not timeout:
            if not result.ready():
                return False, result.status, None
            return True, result.status, result.maybe_throw()
        try:
            value = result.get(timeout=timeout)
        except CeleryTimeoutError:
            return False, result.status, None
        return True, result.status, value


class CeleryInspection(BackendInspection):
    """Celery's views of its workers and their tasks, each worker addressable by its name."""

    @property
    def addresses_workers(self) -> bool:
        """``True``: an ``inspect`` call narrows to the named worker."""
        return True

    @property
    def terminates(self) -> bool:
        """``True``: a revoke with terminate ends the running task on every pool whose worker can end a job.

        A worker that answers that it cannot stop the task refuses it in its reply, which the tool raises.
        """
        return True

    async def ping(self, worker_name: str | None) -> dict[str, Any]:
        """Each answering worker's pong."""
        return await _replies(worker_name, lambda workers: workers.ping())

    async def active_workers(self) -> list[str]:
        """The names of the workers that answer a ping."""
        return list(await self.ping(None))

    async def task_status(self, task_id: str) -> str:
        """The result backend's state of the task (``PENDING`` for a task it does not know)."""
        return await asyncio.to_thread(_state, task_id)

    async def task_result(self, task_id: str, timeout: float | None) -> tuple[bool, str, Any]:
        """The task's ``(ready, status, value)``; a failed task raises its failure."""
        if not timeout:
            return await asyncio.to_thread(_read_result, task_id, timeout)
        return await wait_off_loop(_read_result, task_id, timeout)

    async def cancel(self, task_id: str, terminate: bool) -> str:
        """Revoke the task, with ``terminate`` ending it where it runs, and reply what the workers did.

        A task that has ended is reported with its state and no revoke is sent. A worker whose
        pool cannot end a running task refuses the stop, and the call raises
        ``UnsupportedBackendTool``; a stop no worker confirms within :data:`REPLY_SECONDS` is
        reported as not confirmed, with the task's state, which reads ``REVOKED`` from the moment
        any worker has heard the revoke.
        """
        return await asyncio.to_thread(_revoke, self.label, task_id, terminate)

    async def active_tasks(self, worker_name: str | None) -> dict[str, Any]:
        """Each worker's running tasks, by id."""
        replies = await _replies(worker_name, lambda workers: workers.active())
        return {worker: await _listed(answer) for worker, answer in replies.items()}

    async def reserved_tasks(self) -> dict[str, Any]:
        """Each worker's prefetched tasks, not yet started, by id."""
        replies = await _replies(None, lambda workers: workers.reserved())
        return {worker: await _listed(answer) for worker, answer in replies.items()}

    async def scheduled_tasks(self) -> dict[str, float]:
        """Each task held for its time, by a worker or in the schedule store, by its id, with its due POSIX timestamp.

        A worker that answers an error raises it: a part of the list would read as the whole.
        """
        due: dict[str, float] = {}
        for worker, answer in (await _replies(None, lambda workers: workers.scheduled())).items():
            if not isinstance(answer, list):
                raise RuntimeError(f"Worker {worker} did not list its held tasks: {answer['error']}")  # noqa: TRY004 - a failed command answers an object that holds its error
            for held in answer:
                due[held["request"]["id"]] = _due_ts(held["request"]["id"], held["eta"])
        return due | await asyncio.to_thread(held_jobs.held)

    async def registered_tasks(self, worker_name: str | None) -> dict[str, Any]:
        """Each worker's registered task names."""
        return await _replies(worker_name, lambda workers: workers.registered())

    async def worker_stats(self, worker_name: str | None) -> dict[str, Any]:
        """Each worker's stats: pool, totals, broker and process info."""
        return await _replies(worker_name, lambda workers: workers.stats())

    async def worker_queues(self, worker_name: str | None) -> dict[str, Any]:
        """Each worker's consumed queues."""
        return await _replies(worker_name, lambda workers: workers.active_queues())
