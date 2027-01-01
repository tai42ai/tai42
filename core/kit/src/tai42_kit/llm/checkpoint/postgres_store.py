"""The kit's SQL against a Postgres checkpoint store, behind one module.

The stale-thread query reads the Postgres saver's own ``checkpoints`` table (``checkpoint JSONB``
carrying the checkpoint's ``ts``) joined with the declared waiting retentions; the finished-thread
ledger, the declared retentions, the store-format marker and the shared checkpoint values are kit
tables beside it.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Final, LiteralString, Protocol

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Collection, Sequence
    from contextlib import AbstractAsyncContextManager
    from datetime import datetime

    from psycopg import AsyncConnection
    from psycopg.sql import Composed
    from psycopg_pool import AsyncConnectionPool

FINISHED_TABLE: Final = "tai42_checkpoint_finished"
RETENTION_TABLE: Final = "tai42_checkpoint_retention"
FORMAT_TABLE: Final = "tai42_checkpoint_format"
VALUES_TABLE: Final = "tai42_checkpoint_values"

# The transaction-scoped advisory lock every first build of a kit table takes before its DDL:
# concurrent ``CREATE TABLE IF NOT EXISTS`` statements race in Postgres (a unique violation on the
# type catalog), so the first builds run one at a time.
_BUILD_LOCK_SQL: Final = "SELECT pg_advisory_xact_lock(hashtext(%s))"

# Every act on a thread holds its lock until the act's transaction ends: the writes share it, a delete takes it alone.
_WRITE_LOCK_SQL: Final = "SELECT pg_advisory_xact_lock_shared(hashtextextended(%s, 0))"
_DELETE_LOCK_SQL: Final = "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))"


class Connections(Protocol):
    """Where a statement takes its connection: the store's pool, or :class:`InAct`."""

    def connection(self) -> AbstractAsyncContextManager[AsyncConnection[Any]]:
        """A connection for one use."""
        ...


class InAct:
    """The one connection of an act, for every statement of it."""

    def __init__(self, conn: AsyncConnection[Any]) -> None:
        """``conn`` is in the act's transaction."""
        self.conn = conn

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[AsyncConnection[Any]]:
        """The act's connection, which stays checked out after the use."""
        yield self.conn


@asynccontextmanager
async def thread_act(pool: AsyncConnectionPool, thread_id: str, *, delete: bool) -> AsyncIterator[InAct]:
    """One transaction on ``thread_id``: a delete waits for the thread's writes, and they for it."""
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(_DELETE_LOCK_SQL if delete else _WRITE_LOCK_SQL, (f"{VALUES_TABLE}:{thread_id}",))
        yield InAct(conn)


def _on(table: str, statement: LiteralString) -> Composed:
    """``statement`` on ``table``: each ``{table}`` in it is the table's quoted name."""
    from psycopg import sql

    return sql.SQL(statement).format(table=sql.Identifier(table))


_STALE_THREADS_SQL: Final = (
    "SELECT c.thread_id FROM checkpoints c LEFT JOIN {table} r USING (thread_id) "
    "GROUP BY c.thread_id, r.waiting_minutes "
    "HAVING max((c.checkpoint->>'ts')::timestamptz) < "
    "%(now)s - make_interval(mins => COALESCE(r.waiting_minutes, %(default_minutes)s)) "
    "ORDER BY c.thread_id"
)


async def stale_threads(pool: AsyncConnectionPool, *, now: datetime, default_minutes: int) -> list[str]:
    """The threads whose newest checkpoint is older than their waiting retention before ``now``.

    A thread's waiting retention is the one its owner declared at run start, else ``default_minutes``.
    """
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(_on(RETENTION_TABLE, _STALE_THREADS_SQL), {"now": now, "default_minutes": default_minutes})
        rows = await cur.fetchall()
    return [_first(row) for row in rows]


async def holds_checkpoints(pool: AsyncConnectionPool) -> bool:
    """Whether the saver's ``checkpoints`` table holds any row."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute("SELECT 1 FROM checkpoints LIMIT 1")
        return await cur.fetchone() is not None


async def create_ledger_tables(pool: AsyncConnectionPool) -> None:
    """Create the finished-thread ledger table with its due-time index, and the declared-retention table."""
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(_BUILD_LOCK_SQL, (FINISHED_TABLE,))
        await conn.execute(
            f"CREATE TABLE IF NOT EXISTS {FINISHED_TABLE} (thread_id TEXT PRIMARY KEY, due_at TIMESTAMPTZ NOT NULL)"
        )
        await conn.execute(f"CREATE INDEX IF NOT EXISTS {FINISHED_TABLE}_due ON {FINISHED_TABLE} (due_at)")
        await conn.execute(
            f"CREATE TABLE IF NOT EXISTS {RETENTION_TABLE} "
            "(thread_id TEXT PRIMARY KEY, waiting_minutes INTEGER NOT NULL)"
        )


async def create_value_table(pool: Connections) -> None:
    """Create the table of shared checkpoint values: one row per thread and value digest."""
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(_BUILD_LOCK_SQL, (VALUES_TABLE,))
        await conn.execute(
            f"CREATE TABLE IF NOT EXISTS {VALUES_TABLE} (thread_id TEXT NOT NULL, digest BYTEA NOT NULL, "
            "type TEXT NOT NULL, blob BYTEA NOT NULL, PRIMARY KEY (thread_id, digest))"
        )


async def held_values(pool: Connections, thread_id: str, digests: Collection[str]) -> set[str]:
    """The hex digests among ``digests`` the value table holds for ``thread_id``."""
    if not digests:
        return set()
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            _on(VALUES_TABLE, "SELECT digest FROM {table} WHERE thread_id = %s AND digest = ANY(%s)"),
            (thread_id, [bytes.fromhex(digest) for digest in digests]),
        )
        rows = await cur.fetchall()
    return {bytes(_cell(row, 0)).hex() for row in rows}


async def insert_values(pool: Connections, thread_id: str, rows: Sequence[tuple[str, str, bytes]]) -> None:
    """Insert ``(hex digest, type, blob)`` rows for ``thread_id``; a held digest keeps its row.

    The rows are written in digest order, so two writes that share values lock their rows in one order.
    """
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            _on(
                VALUES_TABLE,
                "INSERT INTO {table} (thread_id, digest, type, blob) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (thread_id, digest) DO NOTHING",
            ),
            [(thread_id, bytes.fromhex(digest), type_, blob) for digest, type_, blob in sorted(rows)],
        )


async def read_values(pool: Connections, thread_id: str, digests: Collection[str]) -> list[tuple[str, str, bytes]]:
    """The ``(hex digest, type, blob)`` rows among ``digests`` the value table holds for ``thread_id``."""
    if not digests:
        return []
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            _on(VALUES_TABLE, "SELECT digest, type, blob FROM {table} WHERE thread_id = %s AND digest = ANY(%s)"),
            (thread_id, [bytes.fromhex(digest) for digest in digests]),
        )
        rows = await cur.fetchall()
    return [(bytes(_cell(row, 0)).hex(), str(_cell(row, 1)), bytes(_cell(row, 2))) for row in rows]


async def thread_values(pool: Connections, thread_id: str) -> set[str]:
    """Every hex digest the value table holds for ``thread_id``."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(_on(VALUES_TABLE, "SELECT digest FROM {table} WHERE thread_id = %s"), (thread_id,))
        rows = await cur.fetchall()
    return {bytes(_cell(row, 0)).hex() for row in rows}


async def delete_values(pool: Connections, thread_id: str) -> None:
    """Delete every value row of ``thread_id``."""
    async with pool.connection() as conn:
        await conn.execute(_on(VALUES_TABLE, "DELETE FROM {table} WHERE thread_id = %s"), (thread_id,))


async def start_threads(pool: AsyncConnectionPool, thread_ids: Sequence[str], waiting_minutes: int | None) -> None:
    """Remove the finished marks of ``thread_ids`` and record their declared waiting (``None`` removes it), at once."""
    ids = list(thread_ids)
    async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        await cur.execute(_on(FINISHED_TABLE, "DELETE FROM {table} WHERE thread_id = ANY(%s)"), (ids,))
        if waiting_minutes is None:
            await cur.execute(_on(RETENTION_TABLE, "DELETE FROM {table} WHERE thread_id = ANY(%s)"), (ids,))
        else:
            await cur.executemany(
                _on(
                    RETENTION_TABLE,
                    "INSERT INTO {table} (thread_id, waiting_minutes) VALUES (%s, %s) "
                    "ON CONFLICT (thread_id) DO UPDATE SET waiting_minutes = EXCLUDED.waiting_minutes",
                ),
                [(thread_id, waiting_minutes) for thread_id in ids],
            )


async def mark_finished(pool: AsyncConnectionPool, thread_ids: Sequence[str], due_at: datetime) -> None:
    """Record ``thread_ids`` as finished, due at ``due_at``."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            _on(
                FINISHED_TABLE,
                "INSERT INTO {table} (thread_id, due_at) VALUES (%s, %s) "
                "ON CONFLICT (thread_id) DO UPDATE SET due_at = EXCLUDED.due_at",
            ),
            [(thread_id, due_at) for thread_id in thread_ids],
        )


async def finished_before(pool: AsyncConnectionPool, cutoff: datetime, limit: int) -> list[str]:
    """Up to ``limit`` thread ids due at or before ``cutoff``, earliest first."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            _on(FINISHED_TABLE, "SELECT thread_id FROM {table} WHERE due_at <= %s ORDER BY due_at, thread_id LIMIT %s"),
            (cutoff, limit),
        )
        rows = await cur.fetchall()
    return [_first(row) for row in rows]


async def forget_threads(pool: AsyncConnectionPool, thread_ids: Sequence[str]) -> None:
    """Remove ``thread_ids`` from the ledger: their finished marks and their declared waiting."""
    ids = list(thread_ids)
    async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        await cur.execute(_on(FINISHED_TABLE, "DELETE FROM {table} WHERE thread_id = ANY(%s)"), (ids,))
        await cur.execute(_on(RETENTION_TABLE, "DELETE FROM {table} WHERE thread_id = ANY(%s)"), (ids,))


async def declared_waiting(pool: AsyncConnectionPool, thread_ids: Sequence[str]) -> dict[str, int]:
    """The recorded declared waiting minutes of those of ``thread_ids`` that have one."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            _on(RETENTION_TABLE, "SELECT thread_id, waiting_minutes FROM {table} WHERE thread_id = ANY(%s)"),
            (list(thread_ids),),
        )
        rows = await cur.fetchall()
    return {_first(row): int(_cell(row, 1)) for row in rows}


async def read_format_generation(pool: AsyncConnectionPool) -> int | None:
    """The store-format generation the marker table records, or ``None`` when none is recorded."""
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(_BUILD_LOCK_SQL, (FORMAT_TABLE,))
            await conn.execute(
                f"CREATE TABLE IF NOT EXISTS {FORMAT_TABLE} "
                "(id SMALLINT PRIMARY KEY CHECK (id = 1), generation INTEGER NOT NULL)"
            )
        async with conn.cursor() as cur:
            await cur.execute(_on(FORMAT_TABLE, "SELECT generation FROM {table} WHERE id = 1"))
            row = await cur.fetchone()
    return None if row is None else int(_first(row))


async def write_format_generation(pool: AsyncConnectionPool, generation: int) -> None:
    """Record ``generation`` unless a generation is already recorded."""
    async with pool.connection() as conn:
        await conn.execute(
            _on(FORMAT_TABLE, "INSERT INTO {table} (id, generation) VALUES (1, %s) ON CONFLICT (id) DO NOTHING"),
            (generation,),
        )


def _cell(row: dict[str, Any] | tuple[Any, ...], index: int) -> Any:
    if isinstance(row, dict):
        return list(row.values())[index]
    return row[index]


def _first(row: dict[str, Any] | tuple[Any, ...]) -> str:
    # The checkpoint pool yields dict rows; a plain connection yields tuples.
    if isinstance(row, dict):
        return next(iter(row.values()))
    return row[0]
