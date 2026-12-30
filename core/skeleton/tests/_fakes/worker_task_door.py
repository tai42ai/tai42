"""A backend's task door over a worker in this process: each job is its JSON alone, run in a context of its own."""

from __future__ import annotations

import asyncio
import contextvars
import json
from collections.abc import Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, cast

import pytest
from tai42_contract.backend import CallbackSchema as ChainedCallback
from tai42_kit.backend import BackendDispatchSettings, CallbackSchema, callback_execution, register_task_branches
from tai42_kit.backend.follow_up import register_follow_up
from tai42_kit.backend.job_run import run_dispatched_tool

from tai42_skeleton.authz import execution

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from tai42_contract.backend.schedule_store import ScheduleStore

    from tai42_skeleton.authz.identity import CallerIdentity

#: The seconds a call waits for its job, and a job may run.
TASK_TIMEOUT_SECONDS = 90
_SETTINGS = BackendDispatchSettings(task_timeout=TASK_TIMEOUT_SECONDS)


class WorkerTaskDoor:
    """The door a test's task branches submit through; ``jobs`` holds the kwargs of each job as they were queued."""

    task_opts: Mapping[str, Any] = {}

    def __init__(self) -> None:
        self.jobs: list[str] = []
        self._runs: list[asyncio.Task[Any]] = []

    async def submit(
        self, args: tuple[Any, ...], kwargs: dict[str, Any], options: dict[str, Any], callback: ChainedCallback | None
    ) -> int:
        self.jobs.append(json.dumps(kwargs))
        chained = None if callback is None else callback.model_dump_json()
        # The worker shares nothing with the submitter but the job.
        run = asyncio.create_task(self._run(len(self.jobs) - 1, chained), context=contextvars.Context())
        self._runs.append(run)
        return len(self._runs) - 1

    async def _run(self, index: int, chained: str | None) -> Any:
        result = await run_dispatched_tool(json.loads(self.jobs[index]), job_id=self.task_id(index), settings=_SETTINGS)
        if chained is not None:
            callback = CallbackSchema.model_validate_json(chained)
            await callback_execution(result, callback, settings=_SETTINGS)
        return result

    async def jobs_ended(self) -> None:
        """Wait for every job queued so far, raising the first failure."""
        await asyncio.gather(*self._runs)

    def task_id(self, handle: int) -> str:
        return f"job-{handle}"

    async def wait(self, handle: int, timeout: float) -> Any:
        return await asyncio.wait_for(self._runs[handle], timeout)


def serve_task_branches(monkeypatch: pytest.MonkeyPatch, identity: CallerIdentity) -> WorkerTaskDoor:
    """Register the task branches of a backend on the running app; its jobs run as ``identity``, never authenticated."""

    @asynccontextmanager
    async def _bound(_runs_as: str | None, **_binding: Any) -> AsyncIterator[CallerIdentity]:
        with execution.execution_identity_scope(identity):
            yield identity

    monkeypatch.setattr(execution, "bind_job_identity", _bound)
    door = WorkerTaskDoor()
    # No test schedules anything: the schedule branch alone reads the store.
    register_task_branches(door, cast("ScheduleStore", None), lambda: _SETTINGS, "stand-in")
    register_follow_up(door, lambda: _SETTINGS, "tai42_backend_stand_in")
    return door


__all__ = ["TASK_TIMEOUT_SECONDS", "WorkerTaskDoor", "serve_task_branches"]
