"""How the fixture items and the scenarios name a secret value without spelling it."""

from __future__ import annotations

import hashlib


def fingerprint(value: str) -> str:
    """What a scenario tells ``value`` by, and never the value."""
    return hashlib.sha256(value.encode()).hexdigest()[:12]


__all__ = ["fingerprint"]
