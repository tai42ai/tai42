"""The inbound-delivery guard channel doors share: one delivery of an id is handled once, a failed one again.

A provider redelivers a webhook it did not see answered, and two deliveries of one id can overlap. A door
claims the delivery's key before any work: :func:`claim_inbound_delivery` sets a lease under a random token
(``SET NX EX``), answers ``None`` when the key already reads ``done`` (the door acks the duplicate) and raises
:class:`DeliveryInFlightError` when another delivery holds the lease (the door answers a retryable status,
never an ack, so the vendor delivers again once the first has finished). On success
:func:`complete_inbound_delivery` replaces the lease with ``done`` for the dedupe window; on failure
:func:`release_inbound_delivery` deletes the key only while it still holds the claim's token, so the
redelivery handles it again. :func:`settle_inbound_delivery` wraps the work in the two.

The lease bounds how long a delivery that died mid-work blocks its redeliveries. The caller owns the key (its
name space) and passes its own async Redis client; this module knows no medium.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, cast

if TYPE_CHECKING:
    from redis.asyncio import Redis

logger = logging.getLogger(__name__)

INBOUND_DELIVERY_LEASE_SECONDS: Final = 120
_DONE: Final = "done"

# KEYS[1] = the delivery's key; ARGV = token, lease seconds, done marker. 1 = claimed, 0 = done, -1 = leased.
_CLAIM_LUA = (
    "if redis.call('SET', KEYS[1], ARGV[1], 'NX', 'EX', ARGV[2]) then return 1 end "
    "if redis.call('GET', KEYS[1]) == ARGV[3] then return 0 end "
    "return -1"
)

# KEYS[1] = the delivery's key; ARGV = token, window seconds, done marker. 1 = done, 0 = the lease is not ours.
_COMPLETE_LUA = (
    "if redis.call('GET', KEYS[1]) == ARGV[1] then "
    "  redis.call('SET', KEYS[1], ARGV[3], 'EX', ARGV[2]) "
    "  return 1 "
    "end "
    "return 0"
)

# KEYS[1] = the delivery's key; ARGV[1] = token. 1 = released, 0 = the lease is not ours.
_RELEASE_LUA = "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end return 0"


@dataclass(frozen=True)
class DeliveryClaim:
    """The lease one delivery holds on its key."""

    key: str
    token: str


class DeliveryInFlightError(Exception):
    """Another delivery of the same id is being handled now."""


class DeliveryLeaseLapsedError(Exception):
    """The delivery's lease was gone when its handling finished: it was no longer the only one handling it."""


async def claim_inbound_delivery(
    redis: Redis, key: str, *, lease_seconds: int = INBOUND_DELIVERY_LEASE_SECONDS
) -> DeliveryClaim | None:
    """Lease ``key`` for this delivery; ``None`` when the delivery is already done.

    Raises :class:`DeliveryInFlightError` when another delivery holds the lease, and ``ValueError`` for a
    ``lease_seconds`` that is not positive.
    """
    if lease_seconds <= 0:
        raise ValueError(f"lease_seconds must be positive, got {lease_seconds}")
    token = secrets.token_hex(16)
    outcome = await cast("Awaitable[int]", redis.eval(_CLAIM_LUA, 1, key, token, str(lease_seconds), _DONE))
    if outcome == 1:
        return DeliveryClaim(key=key, token=token)
    if outcome == 0:
        return None
    raise DeliveryInFlightError(key)


async def complete_inbound_delivery(redis: Redis, claim: DeliveryClaim, *, window_seconds: int) -> None:
    """Mark the claimed delivery ``done`` for ``window_seconds``.

    Raises :class:`DeliveryLeaseLapsedError` when the key no longer holds the claim's token, and
    ``ValueError`` for a ``window_seconds`` that is not positive.
    """
    if window_seconds <= 0:
        raise ValueError(f"window_seconds must be positive, got {window_seconds}")
    completed = await cast(
        "Awaitable[int]", redis.eval(_COMPLETE_LUA, 1, claim.key, claim.token, str(window_seconds), _DONE)
    )
    if completed != 1:
        raise DeliveryLeaseLapsedError(claim.key)


async def release_inbound_delivery(redis: Redis, claim: DeliveryClaim) -> None:
    """Delete the claimed key while it still holds the claim's token, so a redelivery handles it again."""
    released = await cast("Awaitable[int]", redis.eval(_RELEASE_LUA, 1, claim.key, claim.token))
    if released != 1:
        logger.warning("inbound delivery %s: lease already gone at release; nothing released", claim.key)


@asynccontextmanager
async def settle_inbound_delivery(
    open_redis: Callable[[], AbstractAsyncContextManager[Redis]], claim: DeliveryClaim, *, window_seconds: int
) -> AsyncIterator[None]:
    """Complete ``claim`` when the block returns; release it and re-raise when the block raises or is cancelled.

    ``open_redis`` opens the caller's client for each write, so no connection is held across the block.
    """
    try:
        yield
    except BaseException:
        async with open_redis() as redis:
            await release_inbound_delivery(redis, claim)
        raise
    async with open_redis() as redis:
        await complete_inbound_delivery(redis, claim, window_seconds=window_seconds)
