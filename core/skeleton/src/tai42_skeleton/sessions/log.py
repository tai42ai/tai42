"""The session's event log of record: the event's shape, its insert under the record's row lock, its reads.

``seq`` is taken from the record's ``event_seq`` in the insert's transaction, so two writers of one
session's log serialise on its row and the log is totally ordered per session.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from tai42_kit.clients.impl.postgres import Json

from tai42_skeleton.sessions.store import sessions_read

_NEXT_SEQ_SQL: Final = "UPDATE sessions SET event_seq = event_seq + 1 WHERE id = %s RETURNING event_seq"

_INSERT_SQL: Final = (
    "INSERT INTO session_events (session_id, seq, turn, event, data, frame_id) "
    "VALUES (%s, %s, %s, %s, %s, %s) RETURNING at"
)

_COLUMNS: Final = "session_id, seq, turn, at, event, data, frame_id"

_AFTER_SQL: Final = (
    f"SELECT {_COLUMNS} FROM session_events WHERE session_id = %s AND seq > %s "  # noqa: S608 -- constant fragment
    "ORDER BY seq LIMIT %s"
)

_HOLDS_SQL: Final = "SELECT 1 FROM session_events WHERE session_id = %s AND seq = %s"

_NEWEST_SQL: Final = (
    f"SELECT {_COLUMNS} FROM session_events WHERE session_id = %s AND event = %s "  # noqa: S608 -- constant fragment
    "AND (%s::text IS NULL OR frame_id = %s) ORDER BY seq DESC LIMIT 1"
)


@dataclass(frozen=True, slots=True)
class LoggedEvent:
    """One event of a session's log, ``seq`` its id; a ``message.delta`` is live-only and its ``seq`` ``None``."""

    session_id: str
    seq: int | None
    turn: int
    at: datetime
    event: str
    data: dict[str, Any]
    frame_id: str | None = None

    def frame(self) -> dict[str, Any]:
        """The event as its readers receive it."""
        body: dict[str, Any] = {
            "seq": self.seq,
            "session_id": self.session_id,
            "turn": self.turn,
            "at": self.at.isoformat(),
            "event": self.event,
            "data": self.data,
        }
        if self.frame_id is not None:
            body["frame_id"] = self.frame_id
        return body


def _event_of(row: Sequence[Any]) -> LoggedEvent:
    session_id, seq, turn, at, event, data, frame_id = row
    return LoggedEvent(session_id, int(seq), int(turn), at, event, dict(data), frame_id)


async def insert_event(
    conn: Any, session_id: str, turn: int, event: str, data: dict[str, Any], frame_id: str | None
) -> LoggedEvent:
    """Insert one event in ``conn``'s transaction under the next ``seq`` of the session's log."""
    cursor = await conn.execute(_NEXT_SEQ_SQL, (session_id,))
    row = await cursor.fetchone()
    if row is None:
        raise LookupError(f"session {session_id} does not exist")
    seq = int(row[0])
    cursor = await conn.execute(_INSERT_SQL, (session_id, seq, turn, event, Json(data), frame_id))
    (at,) = await cursor.fetchone()
    return LoggedEvent(session_id, seq, turn, at, event, data, frame_id)


async def read_events_after(session_id: str, after: int, *, limit: int = 500) -> list[LoggedEvent]:
    """The log's events after ``seq`` ``after``, oldest first, at most ``limit``."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_AFTER_SQL, (session_id, after, limit))
        return [_event_of(row) for row in await cursor.fetchall()]


async def newest_event(session_id: str, event: str, *, frame_id: str | None = None) -> LoggedEvent | None:
    """The newest ``event`` of the session's log, carrying ``frame_id`` where one is given; ``None`` for none."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_NEWEST_SQL, (session_id, event, frame_id, frame_id))
        row = await cursor.fetchone()
    return None if row is None else _event_of(row)


async def log_holds(session_id: str, seq: int) -> bool:
    """Whether the session's log holds the event ``seq``."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_HOLDS_SQL, (session_id, seq))
        return await cursor.fetchone() is not None


__all__ = ["LoggedEvent", "insert_event", "log_holds", "newest_event", "read_events_after"]
