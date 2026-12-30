"""The lock by which one worker of an installation per interval runs a periodic pass."""

from __future__ import annotations

import secrets

from tai42_kit.clients import RedisConnectionSettings, client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.app.bus_settings import bus_settings


async def take_interval_lock(name: str, interval_seconds: int, redis_settings: RedisConnectionSettings) -> bool:
    """Whether this worker takes the lock ``name`` for the interval, which ends it by its expiry alone.

    It stands under the bus key root, so each installation on one Redis has its own.
    """
    key = f"{bus_settings().key_root}:{name}"
    async with client_ctx(RedisClient, redis_settings) as redis:
        return bool(await redis.set(key, secrets.token_hex(8), nx=True, px=interval_seconds * 1000))
