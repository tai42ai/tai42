"""The doors of the runs that wait on chained calls, from the write of the wait to the end it was served."""

from __future__ import annotations

from datetime import datetime

from tai42_contract.interactions import RunDoor
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.interactions.park_lifetimes import entry_ttl_seconds

from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore

__all__ = ["forget_waiter", "keep_waiter", "record_waiter", "waiter_door"]


def _store() -> InteractionStore:
    return InteractionStore(interactions_settings().key_prefix)


async def record_waiter(chain_key: str, door: RunDoor, *, until: datetime | None) -> None:
    """Keep ``door`` under ``chain_key`` as long as a park to ``until`` is kept; a door held there already stays."""
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        await _store().add_waiter_door(r, chain_key, door, entry_ttl_seconds(until))


async def keep_waiter(chain_key: str, *, until: datetime | None) -> None:
    """Keep the door held under ``chain_key`` as long as a park to ``until`` is kept, never shorter than it stands."""
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        await _store().extend_waiter_door(r, chain_key, entry_ttl_seconds(until))


async def forget_waiter(chain_key: str) -> None:
    """Drop the door held under ``chain_key``, a no-op for none."""
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        await _store().drop_waiter_door(r, chain_key)


async def waiter_door(chain_key: str) -> RunDoor | None:
    """The door held under ``chain_key``, ``None`` for none."""
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        return await _store().read_waiter_door(r, chain_key)
