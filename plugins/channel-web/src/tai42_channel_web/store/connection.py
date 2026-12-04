"""The store's Redis connection and the record-field primitives every family shares.

Every other store submodule reaches Redis through the context helpers here.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from tai42_contract.app import tai42_app
from tai42_kit.clients.impl.redis import RedisClient

from tai42_channel_web.settings import web_redis_settings


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _mint_id() -> str:
    return uuid4().hex


def _as_str(value: str | bytes) -> str:
    return value.decode() if isinstance(value, bytes) else value


def _redis():
    return tai42_app.clients.client_ctx(RedisClient, web_redis_settings())


def tail_redis_ctx():
    """A FRESH, non-pooled store connection with the socket read timeout stripped.

    For the SSE live tail's blocking XREAD, which a blanket read timeout would kill.
    """
    return tai42_app.clients.client_ctx(
        RedisClient, web_redis_settings().model_copy(update={"socket_timeout": None}), fresh=True
    )


def pooled_redis_ctx():
    """A pooled store connection, for a bounded read that releases it immediately."""
    return _redis()
