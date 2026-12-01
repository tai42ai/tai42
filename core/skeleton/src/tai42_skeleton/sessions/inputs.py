"""The input record: where an input came from, who delivered it and where its answer goes, written once at enqueue."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from tai42_kit.clients.impl.postgres import Json

from tai42_skeleton.sessions.store import sessions_read
from tai42_skeleton.sessions.writes import SessionWrite

_COLUMNS: Final = "input_id, session_id, received_at, text, attachments, door, key, reply_to, turn"

_INSERT_SQL: Final = (
    "INSERT INTO session_inputs (input_id, session_id, text, attachments, door, key, reply_to) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING received_at"
)

_GET_SQL: Final = f"SELECT {_COLUMNS} FROM session_inputs WHERE input_id = %s"  # noqa: S608 -- constant fragment

_OF_TURN_SQL: Final = f"SELECT {_COLUMNS} FROM session_inputs WHERE session_id = %s AND turn = %s"  # noqa: S608 -- constant fragment

_ATTACHED_SQL: Final = (
    "SELECT input_id, attachments FROM session_inputs WHERE session_id = %s AND attachments <> '[]'::jsonb"
)


@dataclass(frozen=True, slots=True)
class InputRecord:
    """One input of a session."""

    input_id: str
    session_id: str
    received_at: datetime
    text: str | None
    attachments: list[str]
    door: str
    key: str | None
    reply_to: dict[str, Any] | None
    turn: int | None


async def insert_input(
    write: SessionWrite,
    *,
    input_id: str,
    session_id: str,
    text: str | None,
    attachments: list[str],
    door: str,
    key: str | None,
    reply_to: dict[str, Any] | None,
) -> InputRecord:
    """Write the input record in ``write``'s transaction."""
    cursor = await write.execute(
        _INSERT_SQL,
        (input_id, session_id, text, Json(attachments), door, key, Json(reply_to) if reply_to is not None else None),
    )
    (received_at,) = await cursor.fetchone()
    return InputRecord(input_id, session_id, received_at, text, list(attachments), door, key, reply_to, None)


def _record_of(row: Any) -> InputRecord:
    input_id, session_id, received_at, text, attachments, door, key, reply_to, turn = row
    return InputRecord(input_id, session_id, received_at, text, list(attachments), door, key, reply_to, turn)


async def read_input(input_id: str) -> InputRecord:
    """The input record ``input_id``; one that is not there raises."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_GET_SQL, (input_id,))
        row = await cursor.fetchone()
    if row is None:
        raise LookupError(f"input {input_id} does not exist")
    return _record_of(row)


async def input_of_turn(session_id: str, turn: int) -> InputRecord | None:
    """The input that started turn ``turn`` of the session; ``None`` for a turn no input started."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_OF_TURN_SQL, (session_id, turn))
        row = await cursor.fetchone()
    return None if row is None else _record_of(row)


async def inputs_with_attachments(session_id: str) -> list[tuple[str, list[str]]]:
    """Each input of the session that holds attachments, with their media ids."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_ATTACHED_SQL, (session_id,))
        return [(str(input_id), list(attachments)) for input_id, attachments in await cursor.fetchall()]


__all__ = ["InputRecord", "inputs_with_attachments", "insert_input", "read_input"]
