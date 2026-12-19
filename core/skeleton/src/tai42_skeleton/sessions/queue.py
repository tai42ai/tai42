"""The session's one command queue and its hold: the commands of record, the take of the lease, the release.

A sender's take locks the session's row, then takes a lease nobody holds or that lapsed, in one transaction; a
fork-opened session that is still ``opening`` is taken by its source's holder alone, in a write fenced by its source
lease. The release is a fenced write whose statement reads the queue as it releases: after the renewal took the row it
sees every command a write that held the row committed, and a sender's take waits behind it, so a command written as
the hold ends either keeps the hold or is taken up by its sender.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal, LiteralString

from tai42_contract.sessions import SessionOrigin

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.sessions.settings import sessions_settings
from tai42_skeleton.sessions.store import lock_record_on, sessions_read
from tai42_skeleton.sessions.writes import SessionWrite

#: Every kind of command a session's queue carries.
CommandKind = Literal[
    "open",
    "input",
    "answer",
    "stop",
    "close",
    "agent_version",
    "fork",
    "rewind",
    "engine_turn",
    "fail",
    "wake",
    "sleep",
    "expire",
    "remove",
    "withdraw",
]

_TAKE_HOLD_SQL: Final = (
    "UPDATE sessions SET holder = %(token)s, lease_until = now() + make_interval(secs => %(lease)s) "
    "WHERE id = %(id)s AND (holder IS NULL OR lease_until < now()) "
    "AND (forked_from IS NULL OR state <> 'opening')"
)

# A fork's source holder takes the session it opens with no ``opening`` condition, in a write fenced by its
# lease on the source: the one lease it can meet there is a lost source holder's, which lapses with it.
_TAKE_FORKED_HOLD_SQL: Final = (
    "UPDATE sessions SET holder = %(token)s, lease_until = now() + make_interval(secs => %(lease)s) "
    "WHERE id = %(id)s AND (holder IS NULL OR holder = %(token)s OR lease_until < now())"
)

_RELEASE_SQL: Final = (
    "UPDATE sessions SET holder = NULL, lease_until = NULL WHERE id = %(id)s AND holder = %(token)s "
    "AND NOT EXISTS (SELECT 1 FROM session_commands WHERE session_id = %(id)s AND done_at IS NULL "
    "AND taken_at IS NULL)"
)

_PENDING_SQL: Final = (
    "SELECT id, kind, payload, written_at, taken_at, taken_by FROM session_commands "
    "WHERE session_id = %s AND done_at IS NULL ORDER BY id"
)

_INPUT_MESSAGES_SQL: Final = (
    "SELECT c.session_id, i.reply_to ->> 'message_id' FROM session_commands c "
    "JOIN session_inputs i ON i.input_id = c.payload ->> 'input_id' "
    "WHERE c.kind = 'input' AND c.done_at IS NULL AND i.reply_to ->> 'message_id' IS NOT NULL"
)

_SESSION_INPUT_MESSAGES_SQL: Final = _INPUT_MESSAGES_SQL + " AND c.session_id = %s"

_QUEUED_INPUT_MESSAGES_SQL: Final = _SESSION_INPUT_MESSAGES_SQL + " AND c.taken_at IS NULL"

_ROUTE_INPUT_MESSAGES_SQL: Final = _INPUT_MESSAGES_SQL + " AND i.reply_to ->> 'route' = %s"

_ORIGIN_ENGINE_TURN_SESSIONS_SQL: Final = (
    "SELECT DISTINCT c.session_id FROM session_commands c JOIN sessions s ON s.id = c.session_id "
    "WHERE c.kind = 'engine_turn' AND c.done_at IS NULL AND s.origin -> 'record' ->> 'kind' = %s "
    "AND s.origin -> 'record' ->> 'name' = %s AND s.origin ->> 'key' = %s"
)

_ANSWER_WRITTEN_SQL: Final = (
    "SELECT 1 FROM session_commands WHERE session_id = %s AND kind = 'answer' AND payload ->> 'ask_id' = %s"
)

_INPUT_STOP_SQL: Final = (
    "SELECT id, kind, payload, written_at, taken_at, taken_by FROM session_commands "
    "WHERE session_id = %s AND kind = 'stop' AND payload ->> 'input_id' = %s ORDER BY id LIMIT 1"
)

_QUEUED_INPUT_SQL: Final = (
    "SELECT id, kind, payload, written_at, taken_at, taken_by FROM session_commands "
    "WHERE session_id = %s AND kind = 'input' AND payload ->> 'input_id' = %s AND taken_at IS NULL AND done_at IS NULL"
)

_PENDING_FAIL_SQL: Final = (
    "SELECT id, kind, payload, written_at, taken_at, taken_by FROM session_commands "
    "WHERE session_id = %s AND kind = 'fail' AND done_at IS NULL ORDER BY id LIMIT 1"
)


@dataclass(frozen=True, slots=True)
class Command:
    """One command of record not yet done."""

    id: int
    session_id: str
    kind: CommandKind
    payload: dict[str, Any]
    written_at: datetime
    taken_at: datetime | None
    taken_by: str | None


async def take_hold(session_id: str, token: str) -> bool:
    """Take the session's hold for ``token`` where nobody holds it or the lease lapsed, its row locked first.

    The lock is a statement of its own: behind a release in flight, the update reads the row as the release committed
    it.
    """
    lease = sessions_settings().lease_seconds
    async with skeleton_transaction() as conn:
        await lock_record_on(conn, session_id)
        cursor = await conn.execute(_TAKE_HOLD_SQL, {"token": token, "lease": lease, "id": session_id})
        return cursor.rowcount == 1


async def take_forked_hold(write: SessionWrite, session_id: str, token: str) -> bool:
    """Take the fork-opened session's hold for ``token`` in the source holder's fenced ``write``."""
    lease = sessions_settings().lease_seconds
    cursor = await write.execute(_TAKE_FORKED_HOLD_SQL, {"token": token, "lease": lease, "id": session_id})
    return bool(cursor.rowcount == 1)


async def release_hold(write: SessionWrite, session_id: str, token: str) -> bool:
    """Release the hold of ``token`` where no command waits untaken, in the holder's fenced ``write``.

    ``False`` keeps the hold, a command written since.
    """
    cursor = await write.execute(_RELEASE_SQL, {"token": token, "id": session_id})
    return bool(cursor.rowcount == 1)


def _command(session_id: str, row: Any) -> Command:
    return Command(int(row[0]), session_id, row[1], dict(row[2]), row[3], row[4], row[5])


async def pending_commands(session_id: str) -> list[Command]:
    """The session's commands not done, in the order they were written."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_PENDING_SQL, (session_id,))
        rows = await cursor.fetchall()
    return [_command(session_id, row) for row in rows]


async def _input_messages(sql: LiteralString, params: tuple[str, ...]) -> list[tuple[str, str]]:
    """The ``(session, message)`` pairs ``sql`` selects.

    Each is of a command not done: its session and the route's record of its input's message.
    """
    async with sessions_read() as conn:
        cursor = await conn.execute(sql, params)
        rows = await cursor.fetchall()
    return [(str(row[0]), str(row[1])) for row in rows]


async def queued_input_messages(session_id: str) -> frozenset[str]:
    """The ids of the route's records of the messages whose inputs wait on the session's queue, not yet taken."""
    return frozenset(message for _session, message in await _input_messages(_QUEUED_INPUT_MESSAGES_SQL, (session_id,)))


async def unanswered_input_messages(session_id: str) -> frozenset[str]:
    """The ids of the route's records of the messages whose inputs' commands are not done.

    Each is queued, running, or ended and still owed a reply.
    """
    return frozenset(message for _session, message in await _input_messages(_SESSION_INPUT_MESSAGES_SQL, (session_id,)))


async def route_unanswered_input_messages(route_name: str) -> dict[str, frozenset[str]]:
    """Per session, the ids of route ``route_name``'s records of the messages whose inputs' commands are not done.

    Each is queued, running, or ended and still owed a reply, whatever the session's state; a session owing none is
    absent.
    """
    owed: dict[str, set[str]] = {}
    for session_id, message_id in await _input_messages(_ROUTE_INPUT_MESSAGES_SQL, (route_name,)):
        owed.setdefault(session_id, set()).add(message_id)
    return {session_id: frozenset(messages) for session_id, messages in owed.items()}


async def pending_engine_turn_sessions(origin: SessionOrigin) -> frozenset[str]:
    """The sessions opened for ``origin`` with an ``engine_turn`` command not done.

    Each owes the origin's key its turn's finals, or waits to open one.
    """
    async with sessions_read() as conn:
        cursor = await conn.execute(
            _ORIGIN_ENGINE_TURN_SESSIONS_SQL, (origin.record.kind, origin.record.name, origin.key)
        )
        rows = await cursor.fetchall()
    return frozenset(str(row[0]) for row in rows)


async def pending_engine_turns(session_id: str) -> list[Command]:
    """The session's ``engine_turn`` commands not done.

    Each opened a turn that runs, or that ended still owing its origin a final, or waits to open one.
    """
    return [command for command in await pending_commands(session_id) if command.kind == "engine_turn"]


async def _first_command(
    session_id: str, sql: LiteralString, params: tuple[Any, ...], write: SessionWrite | None
) -> Command | None:
    """The first command ``sql`` selects, read in ``write``'s transaction where one is given."""
    if write is not None:
        cursor = await write.execute(sql, params)
        row = await cursor.fetchone()
    else:
        async with sessions_read() as conn:
            cursor = await conn.execute(sql, params)
            row = await cursor.fetchone()
    return None if row is None else _command(session_id, row)


async def pending_fail(session_id: str, write: SessionWrite | None = None) -> Command | None:
    """The session's first ``fail`` command not done, read in ``write``'s transaction where one is given."""
    return await _first_command(session_id, _PENDING_FAIL_SQL, (session_id,), write)


async def input_stop(session_id: str, input_id: str, write: SessionWrite | None = None) -> Command | None:
    """The first ``stop`` naming input ``input_id``, done or not, read in ``write``'s transaction where one is given."""
    return await _first_command(session_id, _INPUT_STOP_SQL, (session_id, input_id), write)


async def queued_input(write: SessionWrite, session_id: str, input_id: str) -> Command | None:
    """The command of input ``input_id`` while it waits untaken on the session's queue, read in ``write``."""
    return await _first_command(session_id, _QUEUED_INPUT_SQL, (session_id, input_id), write)


async def answer_command_written(write: SessionWrite, session_id: str, ask_id: str) -> bool:
    """Whether the session's queue holds an ``answer`` command for ``ask_id``, done or not, read in ``write``."""
    cursor = await write.execute(_ANSWER_WRITTEN_SQL, (session_id, ask_id))
    return await cursor.fetchone() is not None


async def pending_command(session_id: str, command_id: int) -> Command | None:
    """The session's command ``command_id`` while it is not done, else ``None``."""
    return next((command for command in await pending_commands(session_id) if command.id == command_id), None)


__all__ = [
    "Command",
    "CommandKind",
    "answer_command_written",
    "input_stop",
    "pending_command",
    "pending_commands",
    "pending_engine_turn_sessions",
    "pending_engine_turns",
    "pending_fail",
    "queued_input",
    "queued_input_messages",
    "release_hold",
    "route_unanswered_input_messages",
    "take_forked_hold",
    "take_hold",
    "unanswered_input_messages",
]
