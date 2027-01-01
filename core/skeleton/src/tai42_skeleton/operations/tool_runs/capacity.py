"""The per-worker concurrency slots of background tool runs: the count of taken slots, its reserve and its release."""

from __future__ import annotations

# Exact on the single event loop: no ``await`` stands between a capacity check and its increment.
_ACTIVE_RUNS: int = 0


def reserve_active_slot(limit: int) -> bool:
    """Synchronously claim one of ``limit`` per-worker concurrency slots.

    Check-and-increment is done with no ``await`` between the read and the ``+= 1``, so two
    concurrent submits cannot both pass the check on the single event loop. Returns ``False``
    (no slot taken) when ``limit <= _ACTIVE_RUNS``.
    """
    global _ACTIVE_RUNS
    if limit <= _ACTIVE_RUNS:
        return False
    _ACTIVE_RUNS += 1
    return True


def release_active_slot() -> None:
    """Return one concurrency slot to the pool."""
    global _ACTIVE_RUNS
    _ACTIVE_RUNS -= 1
