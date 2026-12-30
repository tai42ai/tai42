"""The kept renders of the stored files, dropped in every worker by each write that changes who may use a file.

A render kept for its next use was checked for its first reader alone, so a write of who may use a
file ends it: in this process at the write, in every other by a fleet op after it. An act that
writes many files tells the fleet once, at its end (:func:`renders_dropped_once`).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from tai42_skeleton.app import instance
from tai42_skeleton.app.bus.ops import ClearTemplateCache, EvictTemplate, FleetOp
from tai42_skeleton.operations._broadcast import broadcast_after_change


@dataclass
class _Act:
    """One act's block: the task that runs it, and whether a write in it owes the fleet its drop."""

    task: asyncio.Task[Any] | None
    owed: bool = False


_act: ContextVar[_Act | None] = ContextVar("tai42_file_renders_act", default=None)


async def _nothing_more() -> None:
    """This process dropped its own renders at each write."""


@asynccontextmanager
async def renders_dropped_once() -> AsyncIterator[None]:
    """Run an act that writes many files: one fleet op at its end drops their renders, a failed act's too.

    An act with no write and no removal of files sends none. The op waits for every worker's answer,
    so no lock is held around the block. A task started inside it is not the act's: its writes tell
    the fleet themselves.
    """
    act = _Act(asyncio.current_task())
    token = _act.set(act)
    try:
        yield
    finally:
        _act.reset(token)
        if act.owed:
            await broadcast_after_change(ClearTemplateCache(op="clear_template_cache"), _nothing_more)


async def _dropping[T](
    op: FleetOp, change: Callable[[], Awaitable[T]], *, publish_on_failure: tuple[type[Exception], ...] = ()
) -> T:
    """Run ``change``, which drops this process's renders, then ``op`` in the fleet, or once at its act's end."""
    act = _act.get()
    if act is None or act.task is not asyncio.current_task():
        answer, _ = await broadcast_after_change(op, change, publish_on_failure=publish_on_failure)
        return answer
    try:
        answer = await change()
    except publish_on_failure:
        act.owed = True
        raise
    act.owed = True
    return answer


async def write_file_readers(resource_id: str, write: Callable[[], Awaitable[None]]) -> None:
    """Run ``write``, which changes who may use the stored file ``resource_id``, then drop its renders everywhere."""

    async def written() -> None:
        await write()
        instance.app.storage.resource_manager.evict_compiled(resource_id)

    await _dropping(EvictTemplate(op="evict_template", path=resource_id), written)


async def remove_files[T](remove: Callable[[], Awaitable[T]]) -> T:
    """Run ``remove``, which removes stored files and drops their renders here, then drop every render in the fleet.

    A removal that failed may have removed some, so it drops them too.
    """
    return await _dropping(ClearTemplateCache(op="clear_template_cache"), remove, publish_on_failure=(Exception,))


__all__ = ["remove_files", "renders_dropped_once", "write_file_readers"]
