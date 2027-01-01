"""The one read of a key of the conversations Redis that holds a text."""

from __future__ import annotations

from redis.asyncio import Redis
from tai42_kit.clients.redis_text import redis_text

from tai42_skeleton.utils.redis_typing import awaited


async def redis_key_text(client: Redis, key: str) -> str | None:
    """The text stored under ``key``, or ``None`` when the key is absent."""
    raw = await awaited(client.get(key))
    return None if raw is None else redis_text(raw)
