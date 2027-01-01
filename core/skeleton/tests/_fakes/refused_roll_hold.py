"""A roll hold whose entry fails as a store refusing the session would."""

from __future__ import annotations

from .refused_entry import RefusedEntry


def refused_roll_hold() -> RefusedEntry:
    """Raise ``ConnectionError`` on entry; the body never runs."""
    return RefusedEntry(lambda: ConnectionError("the store refused the session"))
