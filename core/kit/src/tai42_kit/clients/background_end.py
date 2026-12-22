"""Ends that outlive the close that began them: each runs as a task of its loop, and the loop's release waits for them.

A close whose caller has no use for the wait hands its slow part over here and returns.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Coroutine
from typing import Any

logger = logging.getLogger(__name__)

# The most a loop's release waits for the ends still running, all together. A stdio MCP server that ignores every
# request to end is killed within 4 s, so only one that cannot be killed reaches it.
_BOUND_SECONDS = 10.0

# Strong references to the running ends: a loop keeps only weak ones to its tasks. Loops on several threads reach the
# set, so it is read and written under the lock.
_ends: set[asyncio.Task[Any]] = set()
_ends_lock = threading.Lock()


def end_in_background(work: Coroutine[Any, Any, object], *, what: str) -> None:
    """Run ``work`` as a task of the running loop named ``what``; a failure is logged, since no caller awaits it."""
    task = asyncio.get_running_loop().create_task(work, name=what)
    with _ends_lock:
        _ends.add(task)
    task.add_done_callback(_ended)


def _ended(task: asyncio.Task[Any]) -> None:
    with _ends_lock:
        _ends.discard(task)
    if task.cancelled():
        return
    if (failure := task.exception()) is not None:
        logger.error("%s failed", task.get_name(), exc_info=failure)


def _running_ends(loop: asyncio.AbstractEventLoop) -> set[asyncio.Task[Any]]:
    with _ends_lock:
        return {task for task in _ends if task.get_loop() is loop}


async def wait_for_background_ends() -> None:
    """Wait until every end of the running loop is done, one begun meanwhile included.

    Raises ``TimeoutError`` naming the ends still running after ``_BOUND_SECONDS``; they are left running.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _BOUND_SECONDS
    while running := _running_ends(loop):
        left = deadline - loop.time()
        if left <= 0:
            names = ", ".join(sorted(task.get_name() for task in running))
            raise TimeoutError(f"still running after {_BOUND_SECONDS} s: {names}")
        await asyncio.wait(running, timeout=left)
