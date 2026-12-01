"""The session's one command queue and its hold: the commands of record, the take of the lease, the release.

The hold is one update that takes a lease nobody holds or that lapsed; a fork-opened session that
is still ``opening`` is taken by its source's holder alone, in a write fenced by its source lease.
The release reads the queue in the same statement, so a command written before it keeps the hold.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from tai42_skeleton.sessions.settings import sessions_settings
from tai42_skeleton.sessions.store import sessions_read, sessions_transaction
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
    "wake",
    "sleep",
    "expire",
    "remove",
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
    """Take the session's hold for ``token`` where nobody holds it or the lease lapsed."""
    lease = sessions_settings().lease_seconds
    async with sessions_transaction() as conn:
        cursor = await conn.execute(_TAKE_HOLD_SQL, {"token": token, "lease": lease, "id": session_id})
        return cursor.rowcount == 1


async def take_forked_hold(write: SessionWrite, session_id: str, token: str) -> bool:
    """Take the fork-opened session's hold for ``token`` in the source holder's fenced ``write``."""
    lease = sessions_settings().lease_seconds
    cursor = await write.execute(_TAKE_FORKED_HOLD_SQL, {"token": token, "lease": lease, "id": session_id})
    return bool(cursor.rowcount == 1)


async def release_hold(session_id: str, token: str) -> bool:
    """Release the hold where no command waits untaken; ``False`` keeps it, a command written since."""
    async with sessions_transaction() as conn:
        cursor = await conn.execute(_RELEASE_SQL, {"token": token, "id": session_id})
        return cursor.rowcount == 1


async def pending_commands(session_id: str) -> list[Command]:
    """The session's commands not done, in the order they were written."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_PENDING_SQL, (session_id,))
        rows = await cursor.fetchall()
    return [Command(int(row[0]), session_id, row[1], dict(row[2]), row[3], row[4], row[5]) for row in rows]


__all__ = ["Command", "CommandKind", "pending_commands", "release_hold", "take_forked_hold", "take_hold"]
