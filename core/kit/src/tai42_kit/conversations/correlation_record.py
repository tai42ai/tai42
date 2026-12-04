"""The correlation record channel plugins share: one stored shape and one lifetime for a parked ask's key.

A channel that parks an ask on a key keeps a :class:`~tai42_contract.channels.Correlation` there. Every
channel stores it the same way: the record's own fields at the top level of a JSON object, beside the
fields the channel keeps for its own decode (``extras``), so a reader of any channel's key finds the
same field names. The key lives exactly as long as the ask: its lifetime is the whole seconds left
until the record's ``ttl_deadline``, and a deadline already passed is refused before anything is stored.

The caller owns the key (its name space) and passes its own async Redis client; this module knows no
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


def remaining_lifetime_seconds(deadline: datetime) -> int:
    """Whole seconds left until ``deadline``, rounded up; zero or less once it has passed."""
    return math.ceil((deadline - datetime.now(UTC)).total_seconds())


def correlation_lifetime_seconds(deadline: datetime) -> int:
    """The lifetime of a key parked until ``deadline``, raising ``ChannelDeliveryError`` once it has passed."""
    remaining = remaining_lifetime_seconds(deadline)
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


async def read_correlation_record(redis: Redis, key: str) -> Correlation | None:
    """The :class:`Correlation` held under ``key``, or ``None`` when the key is free; the key is left as it is."""
    raw = await cast("Awaitable[str | bytes | None]", redis.get(key))
    if raw is None:
        return None
    return decode_correlation_record(raw)[0]
