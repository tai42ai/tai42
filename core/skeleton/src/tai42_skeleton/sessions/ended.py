"""Whether a session has ended — one predicate, one home — and the ended session's texts.

A ``closing`` or ``closed`` session reads as it is; any other state past its ``expires_at`` reads
``expired``, before the ``expire`` command has run.
"""

from __future__ import annotations

from datetime import datetime

from tai42_contract.sessions import SessionRecord, SessionState

#: The states of a session that has ended by its record.
ENDED_STATES: frozenset[SessionState] = frozenset({"closing", "closed", "expired"})


def state_read(record: SessionRecord, now: datetime) -> SessionState:
    """The state every reader reads: the record's, or ``expired`` past the deadline of a session not ended."""
    if record.state in ENDED_STATES:
        return record.state
    if record.expires_at <= now:
        return "expired"
    return record.state


def has_ended(record: SessionRecord, now: datetime) -> bool:
    """Whether the session has ended: ``closing``, ``closed`` or ``expired``, or past its deadline."""
    return state_read(record, now) in ENDED_STATES


def deadline_passed_unwritten(record: SessionRecord, now: datetime) -> bool:
    """Whether the deadline has passed on a session whose record does not yet say it ended."""
    return record.state not in ENDED_STATES and record.expires_at <= now


def ended_detail(record: SessionRecord, now: datetime) -> str | None:
    """The ended session's text without its status (``session <id> is closing``), or ``None`` where it has not ended."""
    state = state_read(record, now)
    if state == "expired":
        return f"session {record.id} expired at {record.expires_at.isoformat()}"
    if state in ENDED_STATES:
        return f"session {record.id} is {state}"
    return None


def fork_refusal(record: SessionRecord, now: datetime) -> str | None:
    """Why the session can no longer be forked: ``closing`` or ``closed``, or its kind's state of it ended."""
    state = state_read(record, now)
    if state in {"closing", "closed"}:
        return f"session {record.id} is {state}"
    if record.kind_state_until is not None and record.kind_state_until <= now:
        return (
            f"session {record.id} cannot be forked: its kind's state of it ended at "
            f"{record.kind_state_until.isoformat()}"
        )
    return None


__all__ = ["ENDED_STATES", "deadline_passed_unwritten", "ended_detail", "fork_refusal", "has_ended", "state_read"]
