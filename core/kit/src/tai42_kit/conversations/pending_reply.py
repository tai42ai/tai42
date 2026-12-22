"""The pending-reply store channel plugins share: one Redis key per question awaiting a reply.

A channel that delivers a question parks its :class:`~tai42_contract.channels.Correlation` under a key
it owns, the record the shared answer ladder reads when the reply arrives. Every channel stores it the
same way: the record's own fields at the top level of a JSON object, beside the fields the channel keeps
for its own decode (``extras``), so a reader of any channel's key finds the same field names. The key
lives for the question's remaining budget (:func:`reply_lifetime_seconds`), so an expired question
cannot capture a later reply. A reservation is set-if-absent: a second question under a held key is
refused with :class:`PendingReplyExistsError` (:func:`reserve_pending_reply`). A withdrawal drops the
record only while it is still held for the withdrawn question (:func:`release_pending_reply_for`), so a
newer question's hold is never released. :class:`RedisCorrelationStore` is the contract
:class:`~tai42_contract.channels.CorrelationStore` over these keys.

The caller owns the key (its name space, its address) and its Redis connection; this module knows no
medium.
"""

from __future__ import annotations

import json
import math
from collections.abc import Awaitable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from tai42_contract.channels import ChannelDeliveryError, Correlation

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from tai42_kit.clients.impl.redis import RedisConnect

# KEYS[1] = the pending key; ARGV[1] = the interaction id. Drops the record only while it is held for
# that interaction, in one atomic step.
_RELEASE_PENDING_REPLY_FOR_LUA = (
    "local raw = redis.call('GET', KEYS[1]) "
    "if not raw then return 0 end "
    "local rec = cjson.decode(raw) "
    "if rec.interaction_id == ARGV[1] then return redis.call('DEL', KEYS[1]) end "
    "return 0"
)


class PendingReplyExistsError(ChannelDeliveryError):
    """Another question already awaits a reply under the key: one pending question per key."""


def seconds_until(deadline: datetime) -> int:
    """Whole seconds from now until ``deadline``, rounded up; zero or less once it has passed."""
    return math.ceil((deadline - datetime.now(UTC)).total_seconds())


def reply_lifetime_seconds(deadline: datetime) -> int:
    """The lifetime of a key holding a question until ``deadline``; a spent deadline raises ``ChannelDeliveryError``."""
    remaining = seconds_until(deadline)
    if remaining <= 0:
        raise ChannelDeliveryError(f"question deadline {deadline.isoformat()} has already passed")
    return remaining


def encode_correlation_record(entry: Correlation, extras: Mapping[str, Any] | None = None) -> str:
    """``entry``'s fields and the channel's ``extras`` as one JSON object.

    An extra that reuses a field name of the record raises ``ValueError``.
    """
    fields = entry.model_dump(mode="json", exclude_none=True)
    if extras is None:
        return json.dumps(fields)
    clashing = sorted(set(extras) & set(Correlation.model_fields))
    if clashing:
        raise ValueError(f"channel extras reuse correlation record fields: {', '.join(clashing)}")
    return json.dumps({**fields, **extras})


def decode_correlation_record(raw: str | bytes) -> tuple[Correlation, dict[str, Any]]:
    """The :class:`Correlation` a stored value holds and the channel's extras beside it."""
    data = json.loads(raw)
    entry = Correlation.model_validate(data)
    extras = {name: value for name, value in data.items() if name not in Correlation.model_fields}
    return entry, extras


async def reserve_correlation_record(
    redis: Redis, key: str, entry: Correlation, *, ttl_seconds: int, extras: Mapping[str, Any] | None = None
) -> bool:
    """Store ``entry`` (and ``extras``) under ``key`` only while the key is free, expiring in ``ttl_seconds``.

    True when the key was free and is now held; False when it is already held, which is left as it is.
    A ``ttl_seconds`` that is not positive raises ``ValueError``: the key would never expire.
    """
    if ttl_seconds <= 0:
        raise ValueError(f"correlation TTL must be positive, got {ttl_seconds}")
    value = encode_correlation_record(entry, extras)
    stored = await cast("Awaitable[bool | None]", redis.set(key, value, nx=True, ex=ttl_seconds))
    return bool(stored)


async def reserve_pending_reply(
    redis: Redis, key: str, entry: Correlation, *, extras: Mapping[str, Any] | None = None
) -> None:
    """Hold ``key`` for ``entry`` (and ``extras``) until the entry's deadline.

    A spent deadline raises ``ChannelDeliveryError``; a key already held raises
    :class:`PendingReplyExistsError`, the held record kept.
    """
    ttl_seconds = reply_lifetime_seconds(entry.ttl_deadline)
    if not await reserve_correlation_record(redis, key, entry, ttl_seconds=ttl_seconds, extras=extras):
        raise PendingReplyExistsError(
            "a question is already pending in this conversation; one pending question at a time — "
            "answer it or let it time out first"
        )


async def read_correlation_record(redis: Redis, key: str) -> Correlation | None:
    """The :class:`Correlation` held under ``key``, or ``None`` when the key is free; the key is left as it is."""
    raw = await cast("Awaitable[str | bytes | None]", redis.get(key))
    if raw is None:
        return None
    return decode_correlation_record(raw)[0]


async def release_pending_reply_for(redis: Redis, key: str, interaction_id: str) -> bool:
    """Drop ``key``'s record only while it is held for ``interaction_id``; True when it was dropped.

    A record of another interaction, or no record, is left as it is. redis-py's async ``eval`` stub
    types a non-awaitable return; it is awaitable at runtime.
    """
    released = await cast("Awaitable[int]", redis.eval(_RELEASE_PENDING_REPLY_FOR_LUA, 1, key, interaction_id))
    return bool(released)


class RedisCorrelationStore:
    """The contract :class:`~tai42_contract.channels.CorrelationStore` over ``<key_prefix><key>`` Redis keys.

    Each value is the shared correlation record. ``connect`` opens the caller's Redis connection for each
    step.
    """

    def __init__(self, key_prefix: str, connect: RedisConnect) -> None:
        """Store records under ``key_prefix`` + the port's key, reached through ``connect``."""
        self._key_prefix = key_prefix
        self._connect = connect

    def _redis_key(self, key: str) -> str:
        return f"{self._key_prefix}{key}"

    async def set_correlation(self, key: str, entry: Correlation, *, ttl_seconds: int) -> bool:
        """Hold ``key`` for ``entry`` for ``ttl_seconds`` unless it is held already; True when it is now held."""
        async with self._connect() as redis:
            return await reserve_correlation_record(redis, self._redis_key(key), entry, ttl_seconds=ttl_seconds)

    async def get_correlation(self, key: str) -> Correlation | None:
        """The record held under ``key``, or ``None``; reading it neither claims nor refreshes it."""
        async with self._connect() as redis:
            return await read_correlation_record(redis, self._redis_key(key))

    async def release_correlation(self, key: str) -> None:
        """Drop any record under ``key``; a free key is left as it is."""
        async with self._connect() as redis:
            await redis.delete(self._redis_key(key))

    async def reserve(self, key: str, entry: Correlation) -> None:
        """Hold ``key`` for ``entry`` until its deadline (:func:`reserve_pending_reply`)."""
        async with self._connect() as redis:
            await reserve_pending_reply(redis, self._redis_key(key), entry)

    async def release_for(self, key: str, interaction_id: str) -> bool:
        """Drop ``key``'s record only while it is held for ``interaction_id`` (:func:`release_pending_reply_for`)."""
        async with self._connect() as redis:
            return await release_pending_reply_for(redis, self._redis_key(key), interaction_id)
