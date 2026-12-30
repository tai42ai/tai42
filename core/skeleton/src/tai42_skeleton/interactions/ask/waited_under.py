"""The note that an attempt waited for a person's answer, under a key its process and its caller's both know.

A caller that waits for the attempt from another process reads it once the attempt ended.
"""

from __future__ import annotations

from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.interactions.settings import interactions_settings, interactions_store_configured
from tai42_skeleton.interactions.store import InteractionStore


async def note_waited_under(key: str, *, for_seconds: int) -> None:
    """Note under ``key`` that its attempt waited for a person; the note stands for ``for_seconds``."""
    settings = interactions_settings()
    async with client_ctx(RedisClient, settings.redis) as r:
        await InteractionStore(settings.key_prefix).note_waited_under(r, key, for_seconds)


async def waited_under(key: str) -> bool:
    """Whether the attempt of ``key`` waited for a person; none did where no store holds questions."""
    if not interactions_store_configured():
        return False
    settings = interactions_settings()
    async with client_ctx(RedisClient, settings.redis) as r:
        return await InteractionStore(settings.key_prefix).waited_under(r, key)


__all__ = ["note_waited_under", "waited_under"]
