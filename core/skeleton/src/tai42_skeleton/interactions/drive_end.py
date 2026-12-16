"""A drive's end: the kills its run owes, completed where the run was taken down while the drive ran.

A kill a live drive turned away keeps its kill-due record; the drive's end is the moment that drive
lets its step go. Where the run's taken-down mark stands, every kill-due record of the run's index
is redelivered then, so the kill completes at once rather than at the reaper's next attempt.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore

logger = logging.getLogger(__name__)

__all__ = ["completing_owed_kills"]


async def _complete_owed_kills(store: InteractionStore, run_delivery_id: str) -> None:
    """Where ``run_delivery_id``'s taken-down mark stands, redeliver each kill-due record of its index.

    A redelivery a live drive turns away moves its record's deadline, as the reaper's does. A raise
    is logged at error and the record stands for the reaper.
    """
    # Imported here: the kill module imports the continuation module, which imports this one.
    from tai42_skeleton.interactions.kill import redeliver_kill

    try:
        async with client_ctx(RedisClient, interactions_settings().redis) as r:
            if not await store.run_killed(r, run_delivery_id):
                return
            for member in await store.run_members(r, run_delivery_id):
                due = await store.read_kill_due(r, member)
                if due is not None and await redeliver_kill(store, due):
                    await store.mark_drive_alive(r, due, interactions_settings().idle_ttl_seconds)
    except Exception:
        logger.exception(
            "completing the kills owed by taken-down run %s at a drive's end failed; their records stand for the "
            "reaper",
            run_delivery_id,
        )


@asynccontextmanager
async def completing_owed_kills(store: InteractionStore, run_delivery_id: str | None) -> AsyncIterator[None]:
    """Around a drive's whole body: at its end, a return or a raise, complete the kills its taken-down run owes.

    A park with no run owes none. A cancellation is no end of the drive: nothing is completed, and
    the reaper completes what the run owes.
    """
    try:
        yield
    except Exception:
        if run_delivery_id is not None:
            await _complete_owed_kills(store, run_delivery_id)
        raise
    if run_delivery_id is not None:
        await _complete_owed_kills(store, run_delivery_id)
