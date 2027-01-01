"""The rules of an address a channel sends to or from: never blank, and bounded."""

from __future__ import annotations

from typing import overload

# Abuse bound on a notification address (``recipient``, ``sender_identity``) and the sink's
# ``audience`` identity — short routing values, not message bodies. Each persists into the
# replayed feed record and ``audience`` also becomes a per-identity Redis key, so an
# unbounded value would bloat a stored frame or mint an oversized key.
NOTIFICATION_ADDRESS_MAX_CHARS = 512


@overload
def non_blank_address(value: str, name: str | None = None) -> str: ...
@overload
def non_blank_address(value: None, name: str | None = None) -> None: ...
def non_blank_address(value: str | None, name: str | None = None) -> str | None:
    """``value``, an address or ``None`` for one left out; a blank one is refused, called ``name`` if given."""
    if value is not None and not value.strip():
        refusal = "must be a non-empty address"
        raise ValueError(refusal if name is None else f"{name} {refusal}")
    return value


def address_within_cap(value: str, name: str = "address") -> str:
    """``value``, of at most ``NOTIFICATION_ADDRESS_MAX_CHARS`` characters; a longer one is refused, called ``name``."""
    if len(value) > NOTIFICATION_ADDRESS_MAX_CHARS:
        raise ValueError(f"{name} must be at most {NOTIFICATION_ADDRESS_MAX_CHARS} characters, got {len(value)}")
    return value
