"""The migration of a state's stored records inside a guarded schema change, and the ``state_migrations`` history.

The rewrite and the history row run on the change's own transaction, under the declaration lock every
writer of the state's records takes, so a migration keeps every record or none.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Json, Jsonb
from tai42_contract.states.models import CompletedOrigin
from tai42_kit.clients.impl.postgres import read_connection

from .base import _StoreBase
from .connection import _pool, _settings


@dataclass(frozen=True, slots=True)
class RecordMigration:
    """What a guarded schema change migrates the stored records with.

    ``migrate`` maps one record row (``target_kind``, ``target_name``, ``subject_kind``, ``subject_key``,
    ``data``) to its new document and raises to refuse the whole change; ``program`` is its source, kept in
    the history, and ``origin`` the provenance every rewritten record's ledger row carries. ``template`` and
    ``path`` are the attachment the change is of, kept in the history too; both ``None`` for a re-declare.
    """

    program: str
    migrate: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
    origin: CompletedOrigin
    template: str | None = None
    path: list[str] | None = None


class _MigrationStore(_StoreBase):
    """The rewrite of a state's records and the ``state_migrations`` table."""

    async def _migrate_records(
        self,
        cur: Any,
        state: str,
        records: AsyncIterator[dict[str, Any]],
        migration: RecordMigration,
        *,
        from_version: int,
        to_version: int,
    ) -> int:
        """Replace every streamed record with its migrated document and record the migration; how many were rewritten.

        Each rewritten record gets one ledger row, and the state one history row.

        The retention sweep deletes without the declaration lock, so a streamed record can be gone by its
        update: it is neither recorded nor counted.
        """
        rewritten = 0
        async for row in records:
            data = await migration.migrate(row)
            subject = (row["target_kind"], row["target_name"], row["subject_kind"], row["subject_key"])
            await cur.execute(
                "UPDATE state_records SET data = %s, updated_at = clock_timestamp() "
                "WHERE state = %s AND target_kind = %s AND target_name = %s AND subject_kind = %s AND subject_key = %s "
                "RETURNING extract(epoch FROM updated_at)::float8 AS seq",
                (Json(data), state, *subject),
            )
            written = await cur.fetchone()
            if written is None:
                continue
            await self._insert_write(cur, state, *subject, written["seq"], migration.origin, [[]], None)
            rewritten += 1
        await cur.execute(
            "INSERT INTO state_migrations "
            "(state, from_version, to_version, program, records, door, actor, template, path) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                state,
                from_version,
                to_version,
                migration.program,
                rewritten,
                migration.origin.door,
                migration.origin.actor,
                migration.template,
                None if migration.path is None else Jsonb(migration.path),
            ),
        )
        return rewritten

    async def list_migrations(self, state: str) -> list[dict[str, Any]]:
        """Every migration applied to the state, newest first."""
        async with (
            _pool(_settings()) as pool,
            read_connection(pool) as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                "SELECT from_version, to_version, program, records, applied_at, door, actor, template, path "
                "FROM state_migrations WHERE state = %s ORDER BY to_version DESC",
                (state,),
            )
            return list(await cur.fetchall())
