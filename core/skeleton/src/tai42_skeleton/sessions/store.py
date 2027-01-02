"""The session record in Postgres: its row, its reads, and the counts the limits and the template delete read."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any, Final

from psycopg import sql
from tai42_contract.sessions import SessionRecord, SessionState
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient, read_connection
from tai42_kit.db import component_store_settings

from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.db.transactions import skeleton_transaction

_COLUMN_NAMES: Final = (
    "id, owner, key, origin, forked_from, agent, agent_version, built_version, started_builds, kind, state, "
    "keep_running, sandbox_profile, network, cpu, memory_mb, disk_class, idle_seconds, sandbox_session_id, "
    "opened_at, last_turn_at, last_work_at, last_files_at, closed_at, expires_at, expiry_cause, kind_state_until, "
    "removal_at, open_work, holder, lease_until"
)

#: The record's columns, in the order :func:`record_of` reads them.
RECORD_COLUMNS: Final = sql.SQL(_COLUMN_NAMES)

_FIELDS: Final = tuple(name.strip() for name in _COLUMN_NAMES.split(","))

_GET_SQL: Final = sql.SQL("SELECT {columns} FROM sessions WHERE id = %s").format(columns=RECORD_COLUMNS)

# A reader's list: the owner's sessions, or, for a restricted key, the ones it opened; the state filter
# compares the state every reader reads (a session past its deadline lists as ``expired``).
_LIST_SQL: Final = sql.SQL(
    "SELECT {columns} FROM sessions WHERE owner = %(owner)s "
    "AND (%(key)s::text IS NULL OR key = %(key)s) "
    "AND (%(agent)s::text IS NULL OR agent = %(agent)s) "
    "AND (%(state)s::text IS NULL OR (CASE WHEN state IN ('closing', 'closed', 'expired') THEN state "
    "WHEN expires_at <= now() THEN 'expired' ELSE state END) = %(state)s) "
    "ORDER BY opened_at DESC, id DESC"
).format(columns=RECORD_COLUMNS)

# The mode a holder's renewal takes: a writer of the row waits behind it and it behind them, while a foreign-key
# insert under the row (an input's, a command's) goes through.
_LOCK_SQL: Final = "SELECT 1 FROM sessions WHERE id = %s FOR NO KEY UPDATE"

_NEWEST_SEQ_SQL: Final = "SELECT event_seq FROM sessions WHERE id = %s"

_FILES_CLOCK_SQL: Final = "UPDATE sessions SET last_files_at = now() WHERE id = %s"

_OWNER_STANDS_SQL: Final = "SELECT EXISTS (SELECT 1 FROM sessions WHERE owner = %s)"

_COUNT_OPEN_SQL: Final = "SELECT count(*) FROM sessions WHERE owner = ANY(%s) AND state <> 'closed'"

_COUNT_OPEN_OF_AGENT_SQL: Final = "SELECT count(*) FROM sessions WHERE agent = %s AND state <> 'closed'"


def record_of(row: Sequence[Any]) -> SessionRecord:
    """The record a ``RECORD_COLUMNS`` row holds."""
    return SessionRecord.model_validate(dict(zip(_FIELDS, row, strict=True)))


@asynccontextmanager
async def sessions_read() -> AsyncIterator[Any]:
    """A connection of the skeleton's pool for stand-alone reads, each statement on its own."""
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        read_connection(pool) as conn,
    ):
        yield conn


async def read_record_on(conn: Any, session_id: str) -> SessionRecord | None:
    """The record of ``session_id`` read on ``conn``; ``None`` where none is."""
    cursor = await conn.execute(_GET_SQL, (session_id,))
    row = await cursor.fetchone()
    return None if row is None else record_of(row)


async def lock_record_on(conn: Any, session_id: str) -> None:
    """Lock the row of ``session_id`` in ``conn``'s transaction ``FOR NO KEY UPDATE``."""
    await conn.execute(_LOCK_SQL, (session_id,))


async def read_record(session_id: str) -> SessionRecord | None:
    """The record of ``session_id``, or ``None`` where the store holds none."""
    async with sessions_read() as conn:
        return await read_record_on(conn, session_id)


async def list_records(
    owner: str, *, key: str | None, state: SessionState | None, agent: str | None
) -> list[SessionRecord]:
    """``owner``'s sessions, newest first; with ``key`` the ones that key opened alone."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_LIST_SQL, {"owner": owner, "key": key, "state": state, "agent": agent})
        return [record_of(row) for row in await cursor.fetchall()]


async def owner_has_sessions_on(conn: Any, owner: str) -> bool:
    """Whether any session of ``owner`` stands, ended ones among them, read on ``conn``."""
    cursor = await conn.execute(_OWNER_STANDS_SQL, (owner,))
    (stands,) = await cursor.fetchone()
    return bool(stands)


async def newest_event_seq(session_id: str) -> int:
    """The ``seq`` of the newest event the session's log holds, ``0`` for none."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_NEWEST_SEQ_SQL, (session_id,))
        row = await cursor.fetchone()
    return 0 if row is None else int(row[0])


async def mark_files_act(session_id: str) -> bool:
    """Write ``last_files_at`` now, one statement on the record; ``False`` where the session no longer exists."""
    async with skeleton_transaction() as conn:
        cursor = await conn.execute(_FILES_CLOCK_SQL, (session_id,))
        return bool(cursor.rowcount == 1)


async def count_open_sessions(principal_ids: Sequence[str]) -> int:
    """The sessions not ``closed`` that ``principal_ids`` own."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_COUNT_OPEN_SQL, (list(principal_ids),))
        row = await cursor.fetchone()
        return int(row[0])


async def count_open_sessions_of_agent(agent: str) -> int:
    """The sessions not ``closed`` built from the template ``agent``."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_COUNT_OPEN_OF_AGENT_SQL, (agent,))
        row = await cursor.fetchone()
        return int(row[0])


__all__ = [
    "RECORD_COLUMNS",
    "count_open_sessions",
    "count_open_sessions_of_agent",
    "list_records",
    "lock_record_on",
    "mark_files_act",
    "newest_event_seq",
    "owner_has_sessions_on",
    "read_record",
    "read_record_on",
    "record_of",
    "sessions_read",
]
