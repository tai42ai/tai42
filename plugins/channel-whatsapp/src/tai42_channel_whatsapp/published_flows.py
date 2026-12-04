"""The published-Flow cache: each ``(waba_id, flow_identity)`` mapped to the Meta flow id it renders as.

The cache has NO TTL — a published Flow persists on Meta, so the id is reused for every form send
sharing that Flow; a cache miss resolves the Flow on the WABA (found by name, else created and
published) and stores it. The miss runs under a per-``(waba_id, flow_identity)`` redis lock
(:func:`flow_resolve_lock`) so concurrent first sends resolve one Flow.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from redis.exceptions import LockError, LockNotOwnedError
from tai42_contract.channels import ChannelDeliveryError

from tai42_channel_whatsapp.redis_connection import whatsapp_redis

logger = logging.getLogger(__name__)


def _flow_key(waba_id: str, flow_identity: str) -> str:
    return f"channel:whatsapp:flow:{waba_id}:{flow_identity}"


def _flow_lock_key(waba_id: str, flow_identity: str) -> str:
    return f"channel:whatsapp:flow-lock:{waba_id}:{flow_identity}"


async def get_cached_flow_id(waba_id: str, flow_identity: str) -> str | None:
    """The published flow id for this ``(waba_id, flow_identity)``, or ``None``."""
    async with whatsapp_redis() as redis:
        raw = await redis.get(_flow_key(waba_id, flow_identity))
    if raw is None:
        return None
    return raw.decode("utf-8") if isinstance(raw, bytes) else raw


async def cache_flow_id(waba_id: str, flow_identity: str, flow_id: str) -> None:
    """Store the published flow id with NO TTL (a published Flow persists on Meta)."""
    async with whatsapp_redis() as redis:
        await redis.set(_flow_key(waba_id, flow_identity), flow_id)


@asynccontextmanager
async def flow_resolve_lock(waba_id: str, flow_identity: str, *, ttl_seconds: float) -> AsyncIterator[None]:
    """Hold the redis lock that lets one send at a time resolve this Flow on this WABA.

    redis-py's ``Lock`` (``SET NX PX`` acquire, compare-and-delete release) under
    ``channel:whatsapp:flow-lock:{waba_id}:{flow_identity}``, held at most
    ``ttl_seconds`` and waited for at most as long. A wait that runs out raises a
    retryable ``ChannelDeliveryError`` (the other send is still publishing). Any other
    lock failure raises ``ChannelDeliveryError``; redis connection errors propagate.
    """
    key = _flow_lock_key(waba_id, flow_identity)
    async with whatsapp_redis() as redis:
        lock = redis.lock(key, timeout=ttl_seconds, blocking_timeout=ttl_seconds)
        try:
            acquired = await lock.acquire()
        except LockError as exc:
            raise ChannelDeliveryError(f"acquiring the WhatsApp Flow resolve lock {key} failed: {exc}") from exc
        if not acquired:
            raise ChannelDeliveryError(
                f"another send is still publishing the WhatsApp Flow for this form (waited {ttl_seconds:.0f}s)",
                retryable=True,
            )
        try:
            yield
        finally:
            try:
                await lock.release()
            except LockNotOwnedError:
                # The lock's TTL ran out first: nothing holds it, so there is nothing to
                # release, and the Flow resolved and cached under it stands without the release.
                logger.exception("flow resolve lock %s expired before release", key)
            except LockError as exc:
                raise ChannelDeliveryError(f"releasing the WhatsApp Flow resolve lock {key} failed: {exc}") from exc
