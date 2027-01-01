"""The background tasks of deliveries and sends, and the grace confirmation that runs as one."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Coroutine
from typing import Any

from tai42_skeleton.app.root_task import spawn_held_root_task
from tai42_skeleton.conversations.cache import get_conversations_manager

logger = logging.getLogger("tai42_skeleton.conversations.delivery")

# Strong references to in-flight delivery / grace tasks so they are not GC'd mid-flight.
_DELIVERY_TASKS: set[asyncio.Task[Any]] = set()


async def _confirm_after_grace(message_id: str, grace_seconds: float) -> None:
    """Confirm a still-``provisional`` record ``delivered`` once its grace window elapses.

    The atomic confirmation is a no-op on a record a receipt already made terminal.
    """
    await asyncio.sleep(grace_seconds)
    await get_conversations_manager().records.confirm_after_grace(message_id, time.time())


def _spawn(coro: Coroutine[Any, Any, Any]) -> None:
    spawn_held_root_task(coro, held=_DELIVERY_TASKS, logger=logger, failure="conversations: delivery task failed")
