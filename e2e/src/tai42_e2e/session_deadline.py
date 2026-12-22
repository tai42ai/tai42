"""How long the e2e sets wait for a session's act, whichever door shows it: its log, its rows, its stored
records, its files, its engine."""

from __future__ import annotations

#: How long a session's act is waited for.
SESSION_DEADLINE = 30.0

__all__ = ["SESSION_DEADLINE"]
