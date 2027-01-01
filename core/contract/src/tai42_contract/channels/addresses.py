"""The rules of an address a channel sends to or from: never blank, and bounded."""

from __future__ import annotations

# Abuse bound on a notification address (``recipient``, ``sender_identity``) and the sink's
# ``audience`` identity — short routing values, not message bodies. Each persists into the
# replayed feed record and ``audience`` also becomes a per-identity Redis key, so an
# unbounded value would bloat a stored frame or mint an oversized key.
NOTIFICATION_ADDRESS_MAX_CHARS = 512


def address_when_present(value: str | None, name: str | None = None) -> str | None:
    """``value``, an address that may be left out; a blank one is refused, called ``name`` where one is given."""
    if value is not None and not value.strip():
        refusal = "must be a non-empty address when present"
        raise ValueError(refusal if name is None else f"{name} {refusal}")
    return value


def address_within_cap(value: str) -> str:
    """``value``, an address of at most ``NOTIFICATION_ADDRESS_MAX_CHARS`` characters; a longer one is refused."""
    if len(value) > NOTIFICATION_ADDRESS_MAX_CHARS:
        raise ValueError(f"address must be at most {NOTIFICATION_ADDRESS_MAX_CHARS} characters, got {len(value)}")
    return value
