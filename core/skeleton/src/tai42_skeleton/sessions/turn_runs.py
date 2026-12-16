"""Whether a turn runs or waits on a session — one predicate, one home — read from its record."""

from __future__ import annotations

from tai42_contract.sessions import SessionRecord, SessionState

#: The states of a session one of whose turns runs, or waits on its pending ask.
TURN_STATES: frozenset[SessionState] = frozenset({"running", "waiting"})


def turn_runs_or_waits(record: SessionRecord) -> bool:
    """Whether a turn of the session runs or waits by its record."""
    return record.state in TURN_STATES


__all__ = ["TURN_STATES", "turn_runs_or_waits"]
