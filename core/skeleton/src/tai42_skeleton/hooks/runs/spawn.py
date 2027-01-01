"""The attempts this process runs: spawning one, counting the live ones and waiting for them to end.

The registry is module state, never a manager's: a config apply drops and rebuilds the hooks manager
while an attempt begun before it keeps running, and the shutdown stop reaches every attempt whichever
manager was current when it began. Nothing here is reset by a settings reset.
"""

from __future__ import annotations

import asyncio
import logging

from tai42_skeleton.app.root_task import spawn_root_task

from .attempt import run_attempt
from .models import HookRun

# The attempts' spawning logs under the name of the hook-run runtime.
logger = logging.getLogger("tai42_skeleton.hooks.runs.runtime")

# Run id -> the attempt task running it in this process, waiting ones included.
_ATTEMPTS: dict[str, asyncio.Task[None]] = {}


def spawn_attempt(job: HookRun) -> asyncio.Task[None] | None:
    """Spawn the attempt of a job this process claimed, as a new root task, and register it.

    The attempt inherits nothing from its spawner: it binds every fact it acts under from the
    job. A job whose attempt is already live in this process is never given a second one; that
    is logged as an error and nothing is spawned.
    """
    live = _ATTEMPTS.get(job.id)
    if live is not None and not live.done():
        logger.error("hook run %s already has a live attempt in this process; no second attempt is spawned", job.id)
        return None
    task: asyncio.Task[None] = spawn_root_task(run_attempt(job), name=f"tai-hook-run-{job.id}")
    _ATTEMPTS[job.id] = task

    def _done(finished: asyncio.Task[None]) -> None:
        if _ATTEMPTS.get(job.id) is finished:
            del _ATTEMPTS[job.id]
        if finished.cancelled():
            return
        exc = finished.exception()
        if exc is not None:
            logger.error("hook run %s: its attempt task died unexpectedly", job.id, exc_info=exc)

    task.add_done_callback(_done)
    return task


def live_attempt_ids() -> frozenset[str]:
    """The run ids with an attempt live in this process."""
    return frozenset(run_id for run_id, task in _ATTEMPTS.items() if not task.done())


def attempt_count() -> int:
    """How many attempts this process runs now, waiting ones included."""
    return sum(1 for task in _ATTEMPTS.values() if not task.done())


async def drain_hook_runs(timeout: float | None = None) -> set[asyncio.Task[None]]:
    """Wait until this process runs no attempt; return the attempts still running when ``timeout`` ran out.

    The registry is re-read until no attempt is left, so attempts spawned while it waits are waited
    on too.
    """
    loop = asyncio.get_running_loop()
    deadline = None if timeout is None else loop.time() + timeout
    while True:
        tasks = {task for task in _ATTEMPTS.values() if not task.done()}
        if not tasks:
            return set()
        remaining = None if deadline is None else max(0.0, deadline - loop.time())
        _done, pending = await asyncio.wait(tasks, timeout=remaining)
        if pending and deadline is not None and loop.time() >= deadline:
            return {task for task in _ATTEMPTS.values() if not task.done()}


__all__ = ["attempt_count", "drain_hook_runs", "live_attempt_ids", "spawn_attempt"]
