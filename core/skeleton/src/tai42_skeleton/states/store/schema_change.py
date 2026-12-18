"""The one writer of a declaration's ``effective_schema`` and of the ``version`` that stamps it.

A re-declare, an attach, a detach, a template replace and a rewrite of an attachment's declarations each
store a recomposed schema, which every stored document of the state must fit. Each goes through
:meth:`_SchemaChangeStore.change_declaration_guarded`, which judges the change over the stored records under
the lock every writer of them takes, and writes the door's own row, the schema, the version and a migration's
records in one transaction.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from tai42_contract.states.pending import HeldPendingSave

from tai42_skeleton.states.outbox.models import HeldRecord, OutboxSubject
from tai42_skeleton.states.outbox.predicates import UNAPPLIED

from .base import _StoreBase
from .migrations import RecordMigration


@dataclass(frozen=True, slots=True)
class HeldUnderLock:
    """The saves with unapplied records on a state, read under its declaration's lock.

    ``saves`` are those the caller's drain counted and that are still outstanding, ``records`` the documents
    they write, and ``written_since`` the ids of every other one: saves written after that drain.
    """

    saves: list[HeldPendingSave]
    records: list[HeldRecord]
    written_since: list[int]


@dataclass(frozen=True, slots=True)
class ChangedDeclaration:
    """What a guarded schema change wrote.

    The declaration's new ``version``, the held saves still outstanding under its lock, and how many records its
    migration rewrote (``None`` with no migration).
    """

    version: int
    held: list[HeldPendingSave]
    migrated: int | None


# Raises to refuse the change: ``(declaration row | None, records per subject kind, held saves, stored records)``.
type Decide = Callable[
    [dict[str, Any] | None, dict[str, int], HeldUnderLock, AsyncIterator[dict[str, Any]]], Awaitable[None]
]
# Writes the door's own row on the change's transaction.
type WriteRow = Callable[[AsyncConnection[Any]], Awaitable[None]]


class _SchemaChangeStore(_StoreBase):
    """The guarded change of a declaration's effective schema."""

    async def change_declaration_guarded(
        self,
        name: str,
        *,
        effective_schema: dict[str, Any],
        decide: Decide,
        write_row: WriteRow,
        held_saves: Sequence[HeldPendingSave] = (),
        migration: RecordMigration | None = None,
        conn: AsyncConnection[Any] | None = None,
    ) -> ChangedDeclaration:
        """Judge and write one change of ``name``'s effective schema in ONE transaction.

        Locks the declaration row ``FOR UPDATE`` (blocking every ``apply_ops``'s ``FOR SHARE``, so no
        record lands mid-guard), reads it, the per-kind record counts and the state's held saves
        (``held_saves``, counted by the caller's drain) under that lock, then awaits ``decide``, which raises
        to refuse: the transaction aborts. Its record stream is read only when iterated. ``write_row`` then
        writes the door's own row, which must leave the declaration stored, and the new schema and a new
        ``version`` are stamped on it. With ``migration`` every record is rewritten through it, and the history
        row written, once the version it leads to is known. With ``conn`` all of it joins the caller's
        transaction.
        """
        async with self._write_cursor(conn) as cur:
            await cur.execute(
                "SELECT effective_schema, subject_kinds, version FROM state_declarations WHERE name = %s FOR UPDATE",
                (name,),
            )
            existing = await cur.fetchone()
            per_kind: dict[str, int] = {}
            if existing is not None:
                await cur.execute(
                    "SELECT subject_kind, count(*) AS n FROM state_records WHERE state = %s GROUP BY subject_kind",
                    (name,),
                )
                per_kind = {row["subject_kind"]: int(row["n"]) for row in await cur.fetchall()}
            held = await self._held_under_lock(cur, name, held_saves)
            async with aclosing(self._records_under_lock(cur.connection, name)) as records:
                await decide(existing, per_kind, held, records)
            await write_row(cur.connection)
            await cur.execute(
                "UPDATE state_declarations SET effective_schema = %s, updated_at = now(), "
                "version = nextval('state_catalog_versions') WHERE name = %s RETURNING version",
                (Jsonb(effective_schema), name),
            )
            version = int((await cur.fetchone())["version"])
            migrated: int | None = None
            if migration is not None and existing is not None:
                async with aclosing(self._records_under_lock(cur.connection, name)) as records:
                    migrated = await self._migrate_records(
                        cur, name, records, migration, from_version=int(existing["version"]), to_version=version
                    )
            return ChangedDeclaration(version=version, held=held.saves, migrated=migrated)

    @staticmethod
    async def _records_under_lock(conn: AsyncConnection[Any], name: str) -> AsyncGenerator[dict[str, Any]]:
        """Every stored record of the state, streamed through a server-side cursor on the guard's transaction."""
        async with conn.cursor(name="state_records_under_lock", row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT target_kind, target_name, subject_kind, subject_key, data FROM state_records "
                "WHERE state = %s ORDER BY target_kind, target_name, subject_kind, subject_key",
                (name,),
            )
            async for row in cur:
                yield row

    @staticmethod
    async def _held_under_lock(cur: Any, name: str, held_saves: Sequence[HeldPendingSave]) -> HeldUnderLock:
        """The state's saves with unapplied records, read under the guard's lock."""
        await cur.execute(
            f"SELECT id, subjects FROM state_outbox WHERE states @> ARRAY[%s]::text[] AND {UNAPPLIED} ORDER BY id",  # noqa: S608 constant status predicates, no input
            (name,),
        )
        known = {int(h.save_id): h for h in held_saves}
        held = HeldUnderLock(saves=[], records=[], written_since=[])
        for row in await cur.fetchall():
            save = known.get(int(row["id"]))
            if save is None:
                held.written_since.append(int(row["id"]))
                continue
            held.saves.append(save)
            for entry in row["subjects"]:
                staged = OutboxSubject.model_validate(entry)
                if staged.state == name and staged.projected is not None:
                    held.records.append(
                        HeldRecord(
                            save_id=save.save_id,
                            held_by=save.held_by,
                            subject=staged.canonical,
                            document=staged.projected,
                        )
                    )
        return held
