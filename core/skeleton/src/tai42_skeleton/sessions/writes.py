"""One transaction over a session's tables, and the holder's fenced form of it.

A fenced write's first statement renews the holder's lease on each session it writes; a renewal
that changes no row raises :class:`LeaseLostError` before anything is written, so a holder whose
lease another took writes nothing. The events a write logged reach the live stream, and the
commands it wrote their wake entries, only after it commits; an event appended with ``publish``
off reaches the stream when its writer publishes it.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Final, LiteralString

from psycopg import sql
from psycopg.abc import QueryNoTemplate
from tai42_contract.sessions import SessionRecord
from tai42_kit.clients.impl.postgres import Json

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.sessions.act_refusals import LeftToNextHolderError
from tai42_skeleton.sessions.lease_terms import LEASE_AHEAD
from tai42_skeleton.sessions.log import LoggedEvent, insert_event
from tai42_skeleton.sessions.settings import sessions_settings
from tai42_skeleton.sessions.store import lock_record_on, read_record_on
from tai42_skeleton.sessions.streams import publish_events, wake_holder

if TYPE_CHECKING:
    from tai42_skeleton.sessions.input_binding import InputBinding
    from tai42_skeleton.sessions.input_shaping import ShapedInput

logger = logging.getLogger(__name__)

_RENEW_SQL: Final = sql.SQL(
    "UPDATE sessions SET lease_until = {lease_ahead} WHERE id = %(id)s AND holder = %(token)s"
).format(lease_ahead=LEASE_AHEAD)

# The record's columns a write may set; a JSONB column's value is adapted as JSON.
_SETTABLE: Final[dict[str, LiteralString]] = {
    "state": "state",
    "built_version": "built_version",
    "started_builds": "started_builds",
    "agent_version": "agent_version",
    "sandbox_session_id": "sandbox_session_id",
    "last_turn_at": "last_turn_at",
    "last_work_at": "last_work_at",
    "last_files_at": "last_files_at",
    "closed_at": "closed_at",
    "expires_at": "expires_at",
    "expiry_cause": "expiry_cause",
    "removal_at": "removal_at",
    "open_work": "open_work",
    "holder": "holder",
    "lease_until": "lease_until",
    "tool_reach": "tool_reach",
}
_JSON_COLUMNS: Final = frozenset({"open_work", "tool_reach"})

_INSERT_COMMAND_SQL: Final = "INSERT INTO session_commands (session_id, kind, payload) VALUES (%s, %s, %s) RETURNING id"
_TAKE_SQL: Final = "UPDATE session_commands SET taken_at = now(), taken_by = %s WHERE id = %s"
_DONE_SQL: Final = "UPDATE session_commands SET done_at = now() WHERE id = %s"
_DONE_ANSWER_SQL: Final = "UPDATE session_commands SET done_at = now(), payload = payload - 'answer' WHERE id = %s"
_INPUT_TURN_SQL: Final = "UPDATE session_inputs SET turn = %s, shaped = %s, binding = %s WHERE input_id = %s"
_NOW_SQL: Final = "SELECT now()"
_TOOL_REACH_SQL: Final = "SELECT tool_reach FROM sessions WHERE id = %s"


class LeaseLostError(LeftToNextHolderError):
    """The holder's lease on a session is another's or lapsed: the holder stops and writes nothing more."""

    def __init__(self, session_id: str) -> None:
        """Name the session whose lease the holder lost."""
        super().__init__(f"the lease on session {session_id} is no longer this holder's")
        self.session_id = session_id


class SessionWrite:
    """The statements of one transaction over a session's tables."""

    def __init__(self, conn: Any) -> None:
        """Bind the write to its transaction's connection."""
        self._conn = conn
        #: The events the write's commit publishes.
        self.logged: list[LoggedEvent] = []
        self.commands: list[tuple[str, int]] = []

    @property
    def conn(self) -> Any:
        """The transaction's connection."""
        return self._conn

    async def now(self) -> Any:
        """The transaction's clock."""
        cursor = await self._conn.execute(_NOW_SQL)
        (now,) = await cursor.fetchone()
        return now

    async def record(self, session_id: str) -> SessionRecord:
        """The record as the transaction reads it; in a fenced write its row is the renewal's already."""
        record = await read_record_on(self._conn, session_id)
        if record is None:
            raise LookupError(f"session {session_id} does not exist")
        return record

    async def lock_record(self, session_id: str) -> None:
        """Lock the record's row ``FOR NO KEY UPDATE``, as a holder's renewal locks it."""
        await lock_record_on(self._conn, session_id)

    async def append(
        self,
        session_id: str,
        turn: int,
        event: str,
        data: dict[str, Any],
        frame_id: str | None = None,
        *,
        work_id: str | None = None,
        publish: bool = True,
    ) -> LoggedEvent:
        """Log one event of the session, stamped with the open work ``work_id`` where it is one's.

        ``publish`` off leaves the event out of ``logged``: the caller publishes it, by :func:`publish_committed`, once
        what it names can be read.
        """
        logged = await insert_event(self._conn, session_id, turn, event, data, frame_id=frame_id, work_id=work_id)
        if publish:
            self.logged.append(logged)
        return logged

    async def set(self, session_id: str, **fields: Any) -> None:
        """Set the record's ``fields``."""
        assignments: list[sql.Composed] = []
        values: list[Any] = []
        for name, value in fields.items():
            assignments.append(sql.SQL("{column} = %s").format(column=sql.SQL(_SETTABLE[name])))
            values.append(Json(value) if name in _JSON_COLUMNS else value)
        statement = sql.SQL("UPDATE sessions SET {assignments} WHERE id = %s").format(
            assignments=sql.SQL(", ").join(assignments)
        )
        await self._conn.execute(statement, (*values, session_id))

    async def write_command(self, session_id: str, kind: str, payload: dict[str, Any]) -> int:
        """Write a command on the session's queue; its wake entry follows the commit."""
        cursor = await self._conn.execute(_INSERT_COMMAND_SQL, (session_id, kind, Json(payload)))
        (command_id,) = await cursor.fetchone()
        self.commands.append((session_id, int(command_id)))
        return int(command_id)

    async def take(self, command_id: int, token: str) -> None:
        """Mark the command taken by the holder ``token``."""
        await self._conn.execute(_TAKE_SQL, (token, command_id))

    async def done(self, command_id: int) -> None:
        """Mark the command done."""
        await self._conn.execute(_DONE_SQL, (command_id,))

    async def done_answer(self, command_id: int) -> None:
        """Mark the ``answer`` command done, its answer released: the row carries the answer only until it is handed."""
        await self._conn.execute(_DONE_ANSWER_SQL, (command_id,))

    async def kept_tool_reach(self, session_id: str) -> list[str] | None:
        """The tool reach the session's row keeps, ``None`` before the open computed one."""
        cursor = await self._conn.execute(_TOOL_REACH_SQL, (session_id,))
        row = await cursor.fetchone()
        return None if row is None or row[0] is None else list(row[0])

    async def set_input_turn(
        self, input_id: str, turn: int, *, shaped: ShapedInput | None, binding: InputBinding | None
    ) -> None:
        """Write the number of the turn the input started, with the input it is handed and the binding it runs under."""
        await self._conn.execute(
            _INPUT_TURN_SQL,
            (
                turn,
                None if shaped is None else Json(shaped.model_dump(mode="json")),
                None if binding is None else Json(binding.model_dump(mode="json")),
                input_id,
            ),
        )

    async def execute(self, sql: QueryNoTemplate, params: Sequence[Any] | dict[str, Any]) -> Any:
        """Run one more statement in the transaction."""
        return await self._conn.execute(sql, params)


async def publish_committed(session_id: str, events: Sequence[LoggedEvent]) -> None:
    """Publish the session's committed ``events`` to its live stream.

    A publish that fails is logged and raises nothing: every reader of the stream reads the log after the last ``seq``
    it read, so a missed entry delays a reader and loses nothing.
    """
    try:
        await publish_events(session_id, events)
    except Exception:
        logger.exception("session %s: the live stream missed %d committed events", session_id, len(events))


async def _after_commit(write: SessionWrite) -> None:
    """Fan the committed write out: its events to the live stream, its commands' wake entries.

    A wake entry that fails is logged and the write stands as committed: a holder's drain and the walk read the queue,
    so a missed entry delays a command and loses nothing.
    """
    by_session: dict[str, list[LoggedEvent]] = {}
    for event in write.logged:
        by_session.setdefault(event.session_id, []).append(event)
    for session_id, events in by_session.items():
        await publish_committed(session_id, events)
    for session_id, command_id in write.commands:
        try:
            await wake_holder(session_id, command_id)
        except Exception:
            logger.exception(
                "session %s: the wake entry of committed command %d was not published", session_id, command_id
            )


@asynccontextmanager
async def session_write() -> AsyncIterator[SessionWrite]:
    """One transaction a door writes in, unfenced: the open's insert, an input, a command."""
    async with skeleton_transaction() as conn:
        write = SessionWrite(conn)
        yield write
    await _after_commit(write)


@asynccontextmanager
async def fenced_write(token: str, session_ids: Sequence[str]) -> AsyncIterator[SessionWrite]:
    """One transaction of the holder ``token``, its first statements the renewal of its lease on each session."""
    lease = sessions_settings().lease_seconds
    async with skeleton_transaction() as conn:
        for session_id in session_ids:
            cursor = await conn.execute(_RENEW_SQL, {"lease": lease, "id": session_id, "token": token})
            if cursor.rowcount != 1:
                raise LeaseLostError(session_id)
        write = SessionWrite(conn)
        yield write
    await _after_commit(write)


__all__ = ["LeaseLostError", "SessionWrite", "fenced_write", "publish_committed", "session_write"]
