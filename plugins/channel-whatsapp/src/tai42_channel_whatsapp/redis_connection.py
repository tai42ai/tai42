"""The connection to the channel's own Redis, which holds every record the channel keeps."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING

from tai42_contract.app import tai42_app
from tai42_kit.clients.impl.redis import RedisClient

from tai42_channel_whatsapp.settings import whatsapp_redis_settings

if TYPE_CHECKING:
    from redis.asyncio import Redis


def whatsapp_redis() -> AbstractAsyncContextManager[Redis]:
    """The plugin's pooled Redis connection for one step (``CHANNEL_WHATSAPP_REDIS_URL``)."""
    return tai42_app.clients.client_ctx(RedisClient, whatsapp_redis_settings())
