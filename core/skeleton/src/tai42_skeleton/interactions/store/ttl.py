"""Deadline, TTL and media-id computation.

The millisecond clocks, the served-media id extraction, the per-key TTL an async
park's horizon needs, and the deadline and TTL of a record the machinery owes a park.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime

from tai42_contract.interactions import InteractionRequest, served_media_id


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
    # reference; https/link/data: items carry none. A data:image is substituted to a
    # served reference before the request is built, so by the time it reaches ``add``
    # only served references remain to index. Both served forms count: the same-origin
    # relative ``{MEDIA_ROUTE_PREFIX}{id}`` an inbox-only ask stores, and the absolute
    # ``TAI_PUBLIC_BASE_URL``-minted reference a channel ask stores — ``served_media_id``
    # extracts the id from either, so a channel ask's bytes key is joined to the group
    # index and TTL-extended past bootstrap idle, never left to 404 while the park lives.
    if not request.media:
        return []
    return [mid for item in request.media if (mid := served_media_id(item.url)) is not None]


def _key_ttl(request: InteractionRequest, idle_ttl: int, now_ms: int) -> int:
    """Return the TTL a question's own keys need.

    An async park with an ``expiry_at`` keeps its keys one retention horizon (``idle_ttl``) past
    its deadline: the seconds remaining to ``expiry_at`` (none when already past it) plus
    ``idle_ttl``. The expiry reaper resolves the park however late it runs within that horizon,
    the same horizon every durable record of the reaper keeps. Every other question uses the flat
    ``idle_ttl``.
    """
    if request.mode == "async" and request.expiry_at is not None:
        return max(0, math.ceil((_expiry_ms(request) - now_ms) / 1000)) + idle_ttl
    return idle_ttl
