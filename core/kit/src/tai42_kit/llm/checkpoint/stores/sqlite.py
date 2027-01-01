"""The ``sqlite`` checkpoint store: LangGraph's async sqlite saver on one shared connection, for development.

The connection is shared across the whole application, so the store is not ready for production
concurrency: every write is one transaction under the store's one lock, which the saver's calls take too.
The kit's own reads take no lock: the saver holds it for as long as a listing is read, and what a listing
gives is resolved meanwhile. Beside the saver's own tables the kit keeps its finished-thread ledger, its
value table and its store-format marker in the same file.
"""

from __future__ import annotations

import asyncio
import copy
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Final, cast, override

from tai42_kit.llm.checkpoint.ledger import WalkedThreadLedger, as_utc
from tai42_kit.llm.checkpoint.providers import CheckpointProvider, CheckpointProviderFacts, register_checkpoint_provider
from tai42_kit.llm.checkpoint.value_store import StoredBlob
from tai42_kit.llm.checkpoint.write import CheckpointWrite

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
    from datetime import datetime

    from langgraph.checkpoint.base import BaseCheckpointSaver

    from tai42_kit.llm.checkpoint.checkpoint import CheckpointResource
    from tai42_kit.llm.checkpoint.retention import ThreadRetention
    from tai42_kit.llm.checkpoint.value_encoding import MsgpackValueEncoding
    from tai42_kit.llm.checkpoint.value_store import CheckpointValueStore

FINISHED_THREADS_TABLE: Final = "tai42_checkpoint_finished"
RETENTION_TABLE: Final = "tai42_checkpoint_retention"
VALUES_TABLE: Final = "tai42_checkpoint_values"
FORMAT_TABLE: Final = "tai42_checkpoint_format"

_LEDGER_SETUP: Final = (
    f"CREATE TABLE IF NOT EXISTS {FINISHED_THREADS_TABLE} (thread_id TEXT PRIMARY KEY, due_at TEXT NOT NULL)",
    f"CREATE INDEX IF NOT EXISTS {FINISHED_THREADS_TABLE}_due ON {FINISHED_THREADS_TABLE} (due_at)",
    f"CREATE TABLE IF NOT EXISTS {RETENTION_TABLE} (thread_id TEXT PRIMARY KEY, waiting_minutes INTEGER NOT NULL)",
)
_VALUES_SETUP: Final = (
    f"CREATE TABLE IF NOT EXISTS {VALUES_TABLE} (thread_id TEXT NOT NULL, digest BLOB NOT NULL, type TEXT NOT NULL, "
    "blob BLOB NOT NULL, PRIMARY KEY (thread_id, digest))"
)
_FORMAT_SETUP: Final = (
    f"CREATE TABLE IF NOT EXISTS {FORMAT_TABLE} (id SMALLINT PRIMARY KEY CHECK (id = 1), generation INTEGER NOT NULL)"
)


def _sqlite_time(at: datetime) -> str:
    # One fixed width, so the stored text orders exactly as the times do.
    return as_utc(at).isoformat(timespec="microseconds")


def _placeholders(count: int) -> str:
    return ", ".join("?" for _ in range(count))


@dataclass(frozen=True)
class SqliteHandle:
    """What everything of the store works on: its aiosqlite connection and the lock that orders its writes."""

    conn: Any
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Any]:
        """The connection for one write: all of the block's statements land, or none."""
        async with self.lock:
            if self.conn.in_transaction:
                # A saver's write stopped before its commit left it open; it never landed.
                await self.conn.rollback()
            try:
                await self.conn.execute("BEGIN IMMEDIATE")
                yield self.conn
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

    async def rows(self, sql: str, params: Sequence[Any] = ()) -> list[Any]:
        """Every row a query answers."""
        async with self.conn.execute(sql, params) as cursor:
            return list(await cursor.fetchall())


class SqliteFinishedThreadLedger(WalkedThreadLedger):
    """The ledger of a sqlite checkpoint store, two tables on its shared connection."""

    def __init__(self, handle: SqliteHandle) -> None:
        """``handle``: the store's connection and its lock."""
        self._handle = handle

    async def setup(self) -> None:
        """Create the ledger tables beside the saver's tables."""
        async with self._handle.transaction() as conn:
            for statement in _LEDGER_SETUP:
                await conn.execute(statement)

    async def start(self, thread_ids: Sequence[str], retention: ThreadRetention | None) -> None:
        """Remove the finished marks of ``thread_ids`` and record (or, for ``None``, remove) their waiting."""
        rows = [(thread_id,) for thread_id in thread_ids]
        async with self._handle.transaction() as conn:
            await conn.executemany(
                f"DELETE FROM {FINISHED_THREADS_TABLE} WHERE thread_id = ?",  # noqa: S608 - the finished table's name is a constant and sqlite binds no name; each thread id is bound
                rows,
            )
            if retention is None:
                await conn.executemany(
                    f"DELETE FROM {RETENTION_TABLE} WHERE thread_id = ?",  # noqa: S608 - the retention table's name is a constant and sqlite binds no name; each thread id is bound
                    rows,
                )
            else:
                await conn.executemany(
                    f"INSERT INTO {RETENTION_TABLE} (thread_id, waiting_minutes) VALUES (?, ?) "  # noqa: S608 - only the retention table's constant name is written in; the id and the minutes are bound
                    "ON CONFLICT (thread_id) DO UPDATE SET waiting_minutes = excluded.waiting_minutes",
                    [(thread_id, retention.waiting_minutes) for thread_id in thread_ids],
                )

    async def mark(self, thread_ids: Sequence[str], due_at: datetime) -> None:
        """Record ``thread_ids`` as finished, due at ``due_at``."""
        when = _sqlite_time(due_at)
        async with self._handle.transaction() as conn:
            await conn.executemany(
                f"INSERT INTO {FINISHED_THREADS_TABLE} (thread_id, due_at) VALUES (?, ?) "  # noqa: S608 - only the finished table's constant name is written in; the id and the due time are bound
                "ON CONFLICT (thread_id) DO UPDATE SET due_at = excluded.due_at",
                [(thread_id, when) for thread_id in thread_ids],
            )

    async def finished_before(self, cutoff: datetime, limit: int) -> list[str]:
        """Up to ``limit`` thread ids due at or before ``cutoff``, earliest first."""
        rows = await self._handle.rows(
            f"SELECT thread_id FROM {FINISHED_THREADS_TABLE} WHERE due_at <= ? ORDER BY due_at, thread_id LIMIT ?",  # noqa: S608 - only the finished table's constant name is written in; the cutoff and the limit are bound
            (_sqlite_time(cutoff), limit),
        )
        return [row[0] for row in rows]

    async def forget(self, thread_ids: Sequence[str]) -> None:
        """Remove ``thread_ids`` from the ledger."""
        rows = [(thread_id,) for thread_id in thread_ids]
        async with self._handle.transaction() as conn:
            for table in (FINISHED_THREADS_TABLE, RETENTION_TABLE):
                await conn.executemany(f"DELETE FROM {table} WHERE thread_id = ?", rows)  # noqa: S608 - ``table`` is one of the two constants the loop goes over; each thread id is bound

    async def declared_waiting(self, thread_ids: Sequence[str]) -> dict[str, int]:
        """The recorded declared waiting of those of ``thread_ids`` that have one."""
        ids = list(thread_ids)
        if not ids:
            return {}
        rows = await self._handle.rows(
            f"SELECT thread_id, waiting_minutes FROM {RETENTION_TABLE} WHERE thread_id IN ({_placeholders(len(ids))})",  # noqa: S608 - a constant table and one ``?`` per id, which sqlite has no array to bind for
            ids,
        )
        return {row[0]: int(row[1]) for row in rows}


class _ValueRows:
    """The value table's statements on the store's connection; the transaction a write is in is its caller's."""

    def __init__(self, handle: SqliteHandle) -> None:
        self._handle = handle

    async def _held(self, thread_id: str, digests: Collection[str], columns: str) -> list[Sequence[Any]]:
        """``columns`` of each row held among ``digests``."""
        ordered = list(digests)
        rows: list[Sequence[Any]] = []
        # One placeholder per digest, a page at a time.
        for start in range(0, len(ordered), 500):
            page = [bytes.fromhex(digest) for digest in ordered[start : start + 500]]
            rows += await self._handle.rows(
                f"SELECT {columns} FROM {VALUES_TABLE} WHERE thread_id = ? AND digest IN ({_placeholders(len(page))})",  # noqa: S608 - ``columns`` is a literal of this class, the table a constant, and one ``?`` stands for each digest
                (thread_id, *page),
            )
        return rows

    async def touch(self, thread_id: str, digests: Collection[str]) -> set[str]:
        """The digests the table does not hold for ``thread_id`` (a row has no retention to re-arm)."""
        wanted = set(digests)
        return wanted - {bytes(row[0]).hex() for row in await self._held(thread_id, wanted, "digest")}

    async def put(self, thread_id: str, blobs: Mapping[str, StoredBlob]) -> None:
        """Insert every blob; a digest already held keeps its row."""
        await self._handle.conn.executemany(
            f"INSERT INTO {VALUES_TABLE} (thread_id, digest, type, blob) VALUES (?, ?, ?, ?) "  # noqa: S608 - only the value table's constant name is written in; the blob and its key are bound
            "ON CONFLICT (thread_id, digest) DO NOTHING",
            [(thread_id, bytes.fromhex(digest), blob.type, blob.data) for digest, blob in blobs.items()],
        )

    async def get(self, thread_id: str, digests: Collection[str]) -> dict[str, StoredBlob]:
        """The held blobs among ``digests``."""
        rows = await self._held(thread_id, digests, "digest, type, blob")
        return {bytes(digest).hex(): StoredBlob(str(type_), bytes(data)) for digest, type_, data in rows}

    async def held_digests(self, thread_id: str) -> set[str]:
        """Every digest ``thread_id`` holds."""
        rows = await self._handle.rows(f"SELECT digest FROM {VALUES_TABLE} WHERE thread_id = ?", (thread_id,))  # noqa: S608 - the value table's name is a constant and sqlite binds no name; the thread id is bound
        return {bytes(row[0]).hex() for row in rows}

    async def delete_thread(self, thread_id: str) -> None:
        """Delete every row of ``thread_id``."""
        await self._handle.conn.execute(f"DELETE FROM {VALUES_TABLE} WHERE thread_id = ?", (thread_id,))  # noqa: S608 - the value table's name is a constant and sqlite binds no name; the deleted thread's id is bound


class SqliteCheckpointValueStore(_ValueRows):
    """Shared values as rows of the value table in the store's file, deleted with their thread; each write commits."""

    async def setup(self) -> None:
        """Create the value table beside the saver's tables."""
        async with self._handle.transaction() as conn:
            await conn.execute(_VALUES_SETUP)

    async def put(self, thread_id: str, blobs: Mapping[str, StoredBlob]) -> None:
        """Insert every blob; a digest already held keeps its row."""
        if blobs:
            async with self._handle.transaction():
                await super().put(thread_id, blobs)

    async def delete_thread(self, thread_id: str) -> None:
        """Delete every row of ``thread_id``."""
        async with self._handle.transaction():
            await super().delete_thread(thread_id)


def _handle(saver: BaseCheckpointSaver) -> SqliteHandle:
    """The connection and the lock ``saver`` was given."""
    given = cast("Any", saver)
    return SqliteHandle(given.conn, given.lock)


def _in_act(saver: BaseCheckpointSaver) -> BaseCheckpointSaver:
    """``saver`` for a caller that holds the store's lock: a copy with a lock of its own."""
    bound = cast("Any", copy.copy(saver))
    bound.lock = asyncio.Lock()
    return bound


@register_checkpoint_provider
class SqliteCheckpointProvider(CheckpointProvider):
    """LangGraph's ``AsyncSqliteSaver`` over one file; the saver stores every channel value in every checkpoint row."""

    name: ClassVar[str] = "sqlite"
    facts: ClassVar[CheckpointProviderFacts] = CheckpointProviderFacts(
        durable=False, retention="sweep", channel_storage="per_checkpoint"
    )

    async def open(self, conn_string: str | None) -> tuple[CheckpointResource, Callable[[], Awaitable[None]]]:
        """Connect to the file ``conn_string`` and set up the saver's and the kit's tables."""
        if conn_string is None:
            raise ValueError(
                "the sqlite checkpoint store has no default connection: it opens only as the deployment's own store, "
                "its file named by LLM_PROVIDER_CHECKPOINT_CONN_STRING"
            )

        import aiosqlite
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        from tai42_kit.llm.checkpoint.checkpoint import CheckpointResource

        conn = await aiosqlite.connect(conn_string)
        handle = SqliteHandle(conn)
        ledger = SqliteFinishedThreadLedger(handle)
        values = SqliteCheckpointValueStore(handle)
        try:
            await AsyncSqliteSaver(conn).setup()
            await ledger.setup()
            await values.setup()
        except BaseException:
            # No cleanup function is returned on this path: close the connection just opened.
            await conn.close()
            raise

        async def close() -> None:
            await conn.close()

        return CheckpointResource(self.name, handle, ledger, values), close

    def saver(self, resource: CheckpointResource) -> BaseCheckpointSaver:
        """An ``AsyncSqliteSaver`` on the shared connection, ordered by the store's lock; :meth:`open` set it up."""
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        saver = AsyncSqliteSaver(resource.handle.conn)
        saver.lock = resource.handle.lock
        saver.is_setup = True
        return saver

    @override
    def value_encoding(self, saver: BaseCheckpointSaver, compress_threshold: int | None) -> MsgpackValueEncoding:
        """The saver's msgpack, never compressed."""
        from tai42_kit.llm.checkpoint.value_encoding import MsgpackValueEncoding

        return MsgpackValueEncoding(saver.serde, None)

    async def save[T](self, write: CheckpointWrite, land: Callable[[BaseCheckpointSaver], Awaitable[T]]) -> T:
        """The values and the saver's write in one transaction, which the saver's own commit ends."""
        handle = _handle(write.saver)
        async with handle.transaction():
            await write.put_missing(_ValueRows(handle))
            return await land(_in_act(write.saver))

    @override
    async def delete_thread(self, saver: BaseCheckpointSaver, values: CheckpointValueStore, thread_id: str) -> None:
        """The thread's values and the saver's delete in one transaction, which the saver's own commit ends."""
        handle = _handle(saver)
        async with handle.transaction():
            await _ValueRows(handle).delete_thread(thread_id)
            await _in_act(saver).adelete_thread(thread_id)

    async def recorded_generation(self, resource: CheckpointResource) -> int | None:
        """The generation the marker table records."""
        async with resource.handle.transaction() as conn:
            await conn.execute(_FORMAT_SETUP)
        rows = await resource.handle.rows(f"SELECT generation FROM {FORMAT_TABLE} WHERE id = 1")  # noqa: S608 - the statement holds no value but the format table's constant name
        return int(rows[0][0]) if rows else None

    async def record_generation(self, resource: CheckpointResource, generation: int) -> None:
        """Record ``generation`` unless one is recorded."""
        async with resource.handle.transaction() as conn:
            await conn.execute(
                f"INSERT INTO {FORMAT_TABLE} (id, generation) VALUES (1, ?) ON CONFLICT (id) DO NOTHING",  # noqa: S608 - only the format table's constant name is written in; the generation is bound
                (generation,),
            )

    async def holds_checkpoints(self, resource: CheckpointResource) -> bool:
        """Whether the saver's ``checkpoints`` table holds a row."""
        return bool(await resource.handle.rows("SELECT 1 FROM checkpoints LIMIT 1"))
