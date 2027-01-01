"""The due record's timing for a continuation."""

from __future__ import annotations

from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import ttl


def continuation_due_timing(settings: InteractionsSettings) -> tuple[int, int]:
    """``(horizon in seconds, first-attempt time in ms)`` for a durable continuation-due record, computed at call time.

    The horizon is the idle retention horizon, from which the store sets the record's deadline and
    its TTL backstop; the first redelivery attempt is seeded one redelivery delay out, so a healthy
    fire clears the record before the reaper would ever redeliver it. Callers pass these to
    ``record_answer`` so the outbox enqueue commits in the SAME transaction as the
    claim; the caller supplies its own ``settings`` (the store holds none).
    """
    now_ms = ttl.now_ms()
    return settings.idle_ttl_seconds, now_ms + int(settings.redelivery_delay_seconds * 1000)


__all__ = ["continuation_due_timing"]
