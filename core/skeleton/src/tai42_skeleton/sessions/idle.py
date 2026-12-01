"""Idle — the one definition, read by the walk, at a sleep's execution and at a remove's on an expired session.

A session is idle when no turn runs or waits and nothing opens or closes (``idle``, ``failed`` or
``expired``), no work is open, no command is queued but a sleep or a remove (the ones that ask), and
the latest of its turn, work and files clocks is more than its ``idle_shutdown_seconds`` ago.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Final

from tai42_contract.sessions import SessionRecord

from tai42_skeleton.sessions.writes import SessionWrite

_IDLE_STATES: Final = frozenset({"idle", "failed", "expired"})

_QUEUED_SQL: Final = (
    "SELECT count(*) FROM session_commands WHERE session_id = %s AND done_at IS NULL "
    "AND kind NOT IN ('sleep', 'remove')"
)


def last_activity(record: SessionRecord) -> datetime:
    """The latest of the session's turn, work and files clocks, or its opening where none is set."""
    clocks = [clock for clock in (record.last_turn_at, record.last_work_at, record.last_files_at) if clock is not None]
    return max(clocks) if clocks else record.opened_at


def idle_by_record(record: SessionRecord, now: datetime) -> bool:
    """The record's half of the definition: its state, its open work and its clocks."""
    if record.state not in _IDLE_STATES or record.open_work:
        return False
    return now - last_activity(record) > timedelta(seconds=record.idle_shutdown_seconds)


async def is_idle(write: SessionWrite, record: SessionRecord, now: datetime) -> bool:
    """The whole definition, read in ``write``'s transaction; a queued sleep or remove is the one asking."""
    if not idle_by_record(record, now):
        return False
    cursor = await write.execute(_QUEUED_SQL, (record.id,))
    (queued,) = await cursor.fetchone()
    return int(queued) == 0


__all__ = ["idle_by_record", "is_idle", "last_activity"]
