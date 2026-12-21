"""How long the park index keeps its entries, barriers and resolution records."""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Final

from tai42_contract.app import tai42_app

# The floor TTL of every entry: a never-resolved entry whose deadline is short or absent still
# lives this long, and a truly abandoned one still drops out instead of leaking forever.
ENTRY_TTL_FLOOR_SECONDS: Final[int] = 30 * 24 * 3600


def entry_ttl_seconds(expiry_at: datetime | None) -> int:
    """An entry's TTL: the floor, extended to outlast its ask's deadline by the redelivery horizon.

    The platform keeps a park with a deadline resolvable for the redelivery horizon past that
    deadline, so a late expiry reaper still resolves it; the entry it reaches lives at least as
    long, by the same rule: the whole seconds remaining to the deadline plus the horizon.
    """
    if expiry_at is None:
        return ENTRY_TTL_FLOOR_SECONDS
    remaining = max(0, math.ceil((expiry_at - datetime.now(UTC)).total_seconds()))
    return max(ENTRY_TTL_FLOOR_SECONDS, remaining + tai42_app.interactions.redelivery_horizon_seconds())


def barrier_ttl_seconds(expiries: Iterable[datetime | None]) -> int:
    """A barrier's TTL: the entry TTL (:func:`entry_ttl_seconds`) of the LATEST deadline it coordinates."""
    deadlines = [expiry for expiry in expiries if expiry is not None]
    if not deadlines:
        return ENTRY_TTL_FLOOR_SECONDS
    return entry_ttl_seconds(max(deadlines))


def resolution_ttl_seconds() -> int:
    """The TTL of a resolution record, and the least of its tombstones': twice the redelivery horizon.

    Both must outlive the last redelivery the reaper can fire, plus reaper-cycle and clock-skew
    margin, the record no longer (it holds a run's outcome). A tombstone holds none: it keeps its
    entry's longer life, so a question that still names its key finds the key's owner.
    """
    return 2 * tai42_app.interactions.redelivery_horizon_seconds()
