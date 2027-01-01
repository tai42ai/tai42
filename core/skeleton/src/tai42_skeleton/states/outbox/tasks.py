"""The root tasks the outbox spawned on its process's serving loop, tracked so that shutdown can wait for them."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

_in_flight: set[asyncio.Task[Any]] = set()


def spawn_tracked(coro: Coroutine[Any, Any, Any], *, name: str) -> asyncio.Task[Any]:
    """Spawn ``coro`` as a root task tracked for shutdown."""
    from tai42_skeleton.app.root_task import spawn_root_task

    task = spawn_root_task(coro, name=name)
    _in_flight.add(task)
    task.add_done_callback(_in_flight.discard)
    return task


def in_flight_tasks() -> set[asyncio.Task[Any]]:
    """The tracked tasks still running."""
    return {task for task in _in_flight if not task.done()}
