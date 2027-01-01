"""The background tasks of deliveries and sends, and the grace confirmation that runs as one."""

from __future__ import annotations

import asyncio
import logging
import time

from tai42_skeleton.app.root_task import spawn_root_task
from tai42_skeleton.conversations.cache import get_conversations_manager

logger = logging.getLogger("tai42_skeleton.conversations.delivery")

# Strong references to in-flight delivery / grace tasks so they are not GC'd mid-flight.
_DELIVERY_TASKS: set[asyncio.Task[None]] = set()


async def _confirm_after_grace(message_id: str, grace_seconds: float) -> None:
    """Confirm a still-``provisional`` record ``delivered`` once its grace window elapses.

    The atomic confirmation is a no-op on a record a receipt already made terminal.
    """
    await asyncio.sleep(grace_seconds)
    await get_conversations_manager().records.confirm_after_grace(message_id, time.time())


def _spawn(coro) -> None:
    task = spawn_root_task(coro)
    _DELIVERY_TASKS.add(task)
    task.add_done_callback(_on_task_done)


def _on_task_done(task: asyncio.Task[None]) -> None:
    _DELIVERY_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("conversations: delivery task failed", exc_info=exc)
