"""The rule of a moment the contract's models keep: timezone-aware, and in UTC."""

from __future__ import annotations

from datetime import UTC, datetime


def utc_instant(value: datetime, name: str) -> datetime:
    """``value`` in UTC; a naive one is refused, the refusal calling it ``name``."""
    if value.tzinfo is None:
        raise ValueError(f"{name} must be timezone-aware (UTC)")
    return value.astimezone(UTC)
