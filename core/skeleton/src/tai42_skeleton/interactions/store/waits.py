"""The note that an attempt waited for a person's answer, under the key its caller reads it by."""

from __future__ import annotations

from redis.asyncio import Redis

from .keys import _StoreKeys


class _StoreWaits(_StoreKeys):
    """The write and the read of an attempt's wait for a person."""

    async def note_waited_under(self, r: Redis, key: str, ttl_seconds: int) -> None:
        """Note for ``ttl_seconds`` that the attempt of ``key`` waited for a person's answer."""
        await r.set(self.waited_under_key(key), "1", ex=ttl_seconds)

    async def waited_under(self, r: Redis, key: str) -> bool:
        """Whether the attempt of ``key`` waited for a person's answer (its ``waited_under_key`` mark stands)."""
        return bool(await r.exists(self.waited_under_key(key)))
