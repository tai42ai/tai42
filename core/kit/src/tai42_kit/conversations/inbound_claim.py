"""The inbound webhook delivery claim channel plugins share.

A vendor may deliver one webhook more than once, and a redelivery can overlap the first. A door
claims the delivery under a key it owns before any side effect (:func:`claim_inbound_delivery`):
the delivery that holds the claim processes it, and an overlapping or later redelivery finds the
claim and does nothing. When the processing raises, the claim is dropped, so the vendor's retry
processes the delivery again.

The caller owns the key and its Redis connection; this module knows no medium.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tai42_kit.clients.impl.redis import RedisConnect


@asynccontextmanager
async def claim_inbound_delivery(connect: RedisConnect, key: str, *, ttl_seconds: int) -> AsyncIterator[bool]:
    """Claim one inbound delivery under ``key`` for ``ttl_seconds``; yields True when this delivery holds it.

    False means another delivery holds the claim (it was processed, or is being processed now): the
    caller acknowledges it and does nothing. When the body raises, the claim is dropped and the error
    propagates, so a retry of the delivery is processed again; a body that returns keeps the claim.
    """
    async with connect() as redis:
        claimed = bool(await redis.set(key, "1", nx=True, ex=ttl_seconds))
    if not claimed:
        yield False
        return
    try:
        yield True
    except BaseException:
        async with connect() as redis:
            await redis.delete(key)
        raise
