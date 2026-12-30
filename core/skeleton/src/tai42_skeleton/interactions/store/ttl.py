"""Deadline, TTL and media-id computation.

The millisecond clocks, the served-media id extraction, the per-key TTL an async
park's horizon needs, the reply list's life, and the deadline and TTL of a record the
machinery owes a park.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime

from tai42_contract.interactions import InteractionRequest

from tai42_skeleton.interactions.served_reference import deployment_media_id


def instant_ms(at: datetime) -> int:
    """``at`` in epoch milliseconds, the unit every stored deadline and index score is kept in."""
    return int(at.timestamp() * 1000)


def now_ms() -> int:
    """The current time in epoch milliseconds."""
    return instant_ms(datetime.now(UTC))


def owed_record_timing(horizon: int, ttl_horizons: int) -> tuple[int, int]:
    """``(deadline_ms, ttl seconds)`` of a record the machinery owes a park, written or moved now.

    The deadline is one ``horizon`` (seconds) from now; the TTL a backstop of ``ttl_horizons`` horizons.
    """
    return now_ms() + horizon * 1000, ttl_horizons * horizon


def reply_ttl(request: InteractionRequest, blocking_grace_seconds: float) -> int:
    """The reply list's life in whole seconds: the time to the question's deadline plus the blocking read's grace.

    The asker's last read of the list may end that much past the deadline.
    """
    return reply_ttl_to(request.timeout_at, blocking_grace_seconds)


def reply_ttl_to(timeout_at: datetime, blocking_grace_seconds: float) -> int:
    """:func:`reply_ttl` of the question whose deadline is ``timeout_at``."""
    remaining = (timeout_at - datetime.now(UTC)).total_seconds()
    return math.ceil(max(0.0, remaining)) + math.ceil(blocking_grace_seconds)


def _created_ms(request: InteractionRequest) -> int:
    return instant_ms(request.created_at)


def _timeout_ms(request: InteractionRequest) -> int:
    return instant_ms(request.timeout_at)


def _expiry_ms(request: InteractionRequest) -> int:
    # Only called for an async request whose ``expiry_at`` is set (guarded at the
    # call site); a None here is a caller bug, never a silent 0.
    if request.expiry_at is None:
        raise ValueError("_expiry_ms called on a request with no expiry_at")
    return instant_ms(request.expiry_at)


def _media_ids_of(request: InteractionRequest) -> list[str]:
    # The stored-media ids a request's media references — items whose url is a served
    # reference of this deployment; https/link/data: items carry none. A data:image is
    # substituted to a served reference before the request is built. Both served forms
    # count: the relative one an inbox-only ask stores and the ``TAI_PUBLIC_BASE_URL`` one
    # a channel ask stores, so a channel ask's bytes key is joined to the group index and
    # TTL-extended past bootstrap idle, never left to 404 while the park lives.
    if not request.media:
        return []
    return [mid for item in request.media if (mid := deployment_media_id(item.url)) is not None]


def _key_ttl(request: InteractionRequest, idle_ttl: int, now_ms: int) -> int:
    """Return the TTL a question's own keys need.

    An async park with an ``expiry_at`` keeps its keys one retention horizon (``idle_ttl``) past
    its deadline: the seconds remaining to ``expiry_at`` (none when already past it) plus
    ``idle_ttl``. The expiry reaper resolves the park however late it runs within that horizon,
    the same horizon every durable record of the reaper keeps. Every other question's keys live
    ``idle_ttl``, or to its ``timeout_at`` where that is later, so it stands while its asker waits.
    """
    if request.mode == "async" and request.expiry_at is not None:
        return max(0, math.ceil((_expiry_ms(request) - now_ms) / 1000)) + idle_ttl
    return max(idle_ttl, math.ceil((_timeout_ms(request) - now_ms) / 1000))
