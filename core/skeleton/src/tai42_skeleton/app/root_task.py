"""Spawn a fire-and-forget root of execution in a fresh context.

A root of execution — a turn, a delivery, a detached continuation drive, a background
run — is not a child of whatever happened to spawn it: it is a NEW outermost run that must
carry only the facts it was given, never the ambient run scope of its spawner. An ordinary
:func:`asyncio.create_task` starts the task on a COPY of the spawner's context, so every
contextvar of a run in flight (its call chain, its run-delivery identity, its bound
execution identity, any scope a caller set) would leak into the new root. This helper
starts the task in a fresh :class:`contextvars.Context` instead, so the root inherits
nothing and binds every ambient fact it needs from explicit arguments. The one fact bound here is
the live monitoring backend, held until the root ends, so a root writes its whole trace to one
backend over a reload.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
from collections.abc import Coroutine
from typing import Any

from tai42_skeleton.monitoring.registry import hold_backend_for_run

__all__ = ["spawn_held_root_task", "spawn_root_task"]


def spawn_root_task(coro: Coroutine[Any, Any, Any], *, name: str | None = None) -> asyncio.Task:
    """Schedule ``coro`` as a new root of execution: a task that inherits no ambient scope of its spawner.

    The task runs in a fresh :class:`contextvars.Context`, so it reads the default of every
    contextvar rather than a copy of the spawner's run scope. A root binds what it needs
    itself, from explicit arguments passed into ``coro``. A fresh context is created per
    call — a context may be entered by only one task at a time, so one is never shared.
    """
    context = contextvars.Context()
    task = asyncio.create_task(coro, name=name, context=context)
    # The task has not begun, so its context is not yet entered.
    hold = context.run(hold_backend_for_run)
    task.add_done_callback(lambda _: hold.release(), context=context)
    return task


def spawn_held_root_task[T](
    coro: Coroutine[Any, Any, T],
    *,
    held: set[asyncio.Task[T]],
    logger: logging.Logger,
    failure: str,
    failure_args: tuple[object, ...] = (),
    name: str | None = None,
) -> asyncio.Task[T]:
    """Spawn ``coro`` as a root task held in ``held`` until it ends; what it raises is logged at ERROR.

    The loop's own reference to a task is weak, so ``held`` keeps it from being collected before it ends. The log
    line is ``failure`` with ``failure_args``, on ``logger``; a cancelled task is not logged.
    """
    task = spawn_root_task(coro, name=name)
    held.add(task)
    task.add_done_callback(
        functools.partial(_held_task_ended, held=held, logger=logger, failure=failure, failure_args=failure_args)
    )
    return task


def _held_task_ended[T](
    task: asyncio.Task[T],
    *,
    held: set[asyncio.Task[T]],
    logger: logging.Logger,
    failure: str,
    failure_args: tuple[object, ...],
) -> None:
    held.discard(task)
    if task.cancelled():
        return
    raised = task.exception()
    if raised is not None:
        logger.error(failure, *failure_args, exc_info=raised)
