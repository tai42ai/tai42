"""The input record: where an input came from, who delivered it and where its answer goes, written once at enqueue.

``shaped`` and ``binding`` are written where its turn starts, for an input its door shaped there. A media its
attachments or its shaped input name that is bound to the input is released with it, and one its attachments name
returns to pending where the input is never written; a media a channel's ingest bound to its message stays the
message's.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from tai42_kit.clients.impl.postgres import Json

from tai42_skeleton.interactions.media_ingest import release_media_of_input, unbind_media_from_input
from tai42_skeleton.sessions.input_binding import BoundInput, InputBinding
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.sessions.store import sessions_read
from tai42_skeleton.sessions.writes import SessionWrite

_COLUMNS: Final = "input_id, session_id, received_at, text, attachments, door, key, reply_to, turn, shaped, binding"

_INSERT_SQL: Final = (
    "INSERT INTO session_inputs (input_id, session_id, text, attachments, door, key, reply_to) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING received_at"
)

_GET_SQL: Final = f"SELECT {_COLUMNS} FROM session_inputs WHERE input_id = %s"  # noqa: S608 -- constant fragment

_OF_TURN_SQL: Final = f"SELECT {_COLUMNS} FROM session_inputs WHERE session_id = %s AND turn = %s"  # noqa: S608 -- constant fragment

# The media an input's record names: those its sender sent, then those of the input its turn was handed.
_ATTACHED_SQL: Final = (
    "SELECT input_id, media FROM ("
    "SELECT input_id, attachments || COALESCE(shaped -> 'attachments', '[]'::jsonb) AS media "
    "FROM session_inputs WHERE session_id = %s) AS named WHERE media <> '[]'::jsonb"
)


@dataclass(frozen=True, slots=True)
class InputRecord:
    """One input of a session.

    ``shaped`` is the input its turn was handed where its door shaped it, ``binding`` the state binding that turn runs
    under; ``text`` and ``attachments`` stay what the sender sent.
    """

    input_id: str
    session_id: str
    received_at: datetime
    text: str | None
    attachments: list[str]
    door: str
    key: str | None
    reply_to: dict[str, Any] | None
    turn: int | None
    shaped: ShapedInput | None = None
    binding: InputBinding | None = None

    @property
    def bound(self) -> BoundInput | None:
        """The input bound to its state binding, ``None`` where its turn runs under none."""
        if self.binding is None:
            return None
        if self.shaped is None:
            raise LookupError(f"input {self.input_id} holds a state binding and no shaped input")
        return BoundInput(self.binding, self.shaped)

    def echo(self) -> dict[str, Any]:
        """The input as its log events carry it: ``{input_id, text, attachments, door, reply_to?}``."""
        echo: dict[str, Any] = {
            "input_id": self.input_id,
            "text": self.text,
            "attachments": self.attachments,
            "door": self.door,
        }
        if self.reply_to is not None:
            echo["reply_to"] = self.reply_to
        return echo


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
    input_id, session_id, received_at, text, attachments, door, key, reply_to, turn, shaped, binding = row
    return InputRecord(
        input_id,
        session_id,
        received_at,
        text,
        list(attachments),
        door,
        key,
        reply_to,
        turn,
        None if shaped is None else ShapedInput.model_validate(shaped),
        None if binding is None else InputBinding.model_validate(binding),
    )


async def find_input(input_id: str) -> InputRecord | None:
    """The input record ``input_id``, ``None`` where it is not there."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_GET_SQL, (input_id,))
        row = await cursor.fetchone()
    return None if row is None else _record_of(row)


async def read_input(input_id: str) -> InputRecord:
    """The input record ``input_id``; one that is not there raises."""
    return _existing(input_id, await find_input(input_id))


async def read_input_in(write: SessionWrite, input_id: str) -> InputRecord:
    """The input record ``input_id`` read in ``write``'s transaction; one that is not there raises."""
    cursor = await write.execute(_GET_SQL, (input_id,))
    row = await cursor.fetchone()
    return _existing(input_id, None if row is None else _record_of(row))


def _existing(input_id: str, record: InputRecord | None) -> InputRecord:
    if record is None:
        raise LookupError(f"input {input_id} does not exist")
    return record


async def input_of_turn(session_id: str, turn: int) -> InputRecord | None:
    """The input that started turn ``turn`` of the session; ``None`` for a turn no input started."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_OF_TURN_SQL, (session_id, turn))
        row = await cursor.fetchone()
    return None if row is None else _record_of(row)


async def inputs_with_attachments(session_id: str) -> list[tuple[str, list[str]]]:
    """Each input of the session whose record names media, with their ids: those sent, then those it was handed."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_ATTACHED_SQL, (session_id,))
        return [(str(input_id), list(dict.fromkeys(media))) for input_id, media in await cursor.fetchall()]


async def release_input_media(input_id: str, media_ids: Sequence[str]) -> None:
    """Make every media the input ``input_id`` owns due for the media retention reaper."""
    for media_id in media_ids:
        await release_media_of_input(media_id, input_id=input_id)


async def unbind_input_media(input_id: str, media_ids: Sequence[str]) -> None:
    """Return every media bound to the input ``input_id`` to pending; a media not bound to it is left as it is."""
    for media_id in media_ids:
        await unbind_media_from_input(media_id, input_id=input_id)


__all__ = [
    "InputRecord",
    "find_input",
    "inputs_with_attachments",
    "insert_input",
    "read_input",
    "read_input_in",
    "release_input_media",
    "unbind_input_media",
]
