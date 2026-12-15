"""The ``state_declarations`` table — reads, guarded upsert, the version probes, and record counts/field stats.

Every write to a declaration row draws its ``version`` from the ``state_catalog_versions`` sequence in the
statement that changes it, so a version never repeats for a name, even across a delete and a re-create, and a
reader keyed on the version it read never serves a derived artifact across a change.
"""

from __future__ import annotations

import inspect
from collections.abc import Sequence
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from tai42_contract.states.errors import DeclarationInUseError
from tai42_contract.states.pending import HeldPendingSave
from tai42_kit.clients.impl.postgres import read_connection

from tai42_skeleton.states.outbox.models import HeldRecord, OutboxSubject
from tai42_skeleton.states.outbox.predicates import UNAPPLIED

from .base import _StoreBase
from .connection import _pool, _settings

# Every attachment on one state with the attached template's version and stored body.
_ATTACHMENT_ROWS = (
    "SELECT m.template, m.path, m.parameters, m.declarations, mo.version AS template_version, mo.body "
    "FROM state_attachments m JOIN state_templates mo ON mo.name = m.template "
    "WHERE m.state = %s ORDER BY m.template"
)


class _DeclarationStore(_StoreBase):
    """The ``state_declarations`` table + its record counts and per-field/per-kind stats."""

    async def get_declaration(self, name: str) -> dict[str, Any] | None:
        async with (
            _pool(_settings()) as pool,
            read_connection(pool) as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                "SELECT name, description, schema, effective_schema, subject_kinds, default_subject_kind, "
                "retention_days, updated_at, version FROM state_declarations WHERE name = %s",
                (name,),
            )
            return await cur.fetchone()

    async def list_declarations(self) -> list[dict[str, Any]]:
        async with (
            _pool(_settings()) as pool,
            read_connection(pool) as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                "SELECT name, description, schema, effective_schema, subject_kinds, default_subject_kind, "
                "retention_days, updated_at, version FROM state_declarations ORDER BY name"
            )
            return list(await cur.fetchall())

    async def declaration_version(self, name: str) -> int | None:
        """The declaration row's ``version``, or ``None`` when ``name`` is not declared — the catalog probe."""
        async with self._read_cursor(None) as cur:
            await cur.execute("SELECT version FROM state_declarations WHERE name = %s", (name,))
            row = await cur.fetchone()
            return None if row is None else int(row["version"])

    async def declaration_versions(self, names: Sequence[str]) -> dict[str, int]:
        """Each declared name's row ``version`` in one statement; an undeclared name is absent from the result."""
        async with self._read_cursor(None) as cur:
            await cur.execute("SELECT name, version FROM state_declarations WHERE name = ANY(%s)", (list(names),))
            return {row["name"]: int(row["version"]) for row in await cur.fetchall()}

    async def declaration_scalars(
        self, name: str, *, conn: AsyncConnection[Any] | None = None
    ) -> tuple[int, list[str], str] | None:
        """``(version, subject_kinds, default_subject_kind)`` of a declaration, or ``None`` when undeclared.

        The narrow read a record door's subject admission needs, never the heavy JSON columns.
        """
        async with self._read_cursor(conn) as cur:
            await cur.execute(
                "SELECT version, subject_kinds, default_subject_kind FROM state_declarations WHERE name = %s",
                (name,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            return int(row["version"]), list(row["subject_kinds"]), row["default_subject_kind"]

    async def read_state_entry_rows(self, cur: Any, state: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """``(effective_schema, attachment rows)`` of a declared state, on the caller's (locked) transaction."""
        await cur.execute("SELECT effective_schema FROM state_declarations WHERE name = %s", (state,))
        row = await cur.fetchone()
        if row is None:
            raise AssertionError("the caller holds the declaration row lock")
        await cur.execute(_ATTACHMENT_ROWS, (state,))
        return row["effective_schema"], list(await cur.fetchall())

    async def read_state_catalog_rows(self, state: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """``(declaration row, attachment rows)`` read consistently in one transaction; ``(None, [])`` when undeclared.

        The declaration row is read ``FOR SHARE``, so no attachment or attached-template write
        (each locks the declaration ``FOR UPDATE``) lands between the two reads.
        """
        async with (
            _pool(_settings()) as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                "SELECT name, description, schema, effective_schema, subject_kinds, default_subject_kind, "
                "retention_days, updated_at, version FROM state_declarations WHERE name = %s FOR SHARE",
                (state,),
            )
            row = await cur.fetchone()
            if row is None:
                return None, []
            await cur.execute(_ATTACHMENT_ROWS, (state,))
            return row, list(await cur.fetchall())

    async def lock_declarations(self, names: list[str], *, conn: AsyncConnection[Any]) -> None:
        """Take each named declaration row ``FOR UPDATE`` on the caller's transaction, in sorted name order."""
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT name FROM state_declarations WHERE name = ANY(%s) ORDER BY name FOR UPDATE",
                (sorted(set(names)),),
            )
            await cur.fetchall()

    async def upsert_declaration(
        self,
        name: str,
        description: str,
        schema: dict[str, Any],
        subject_kinds: list[str],
        default_subject_kind: str,
        retention_days: int | None,
        effective_schema: dict[str, Any] | None = None,
    ) -> None:
        """The bare declaration upsert — no guard.

        Service-level writes go through :meth:`upsert_declaration_guarded`; this raw op backs
        tests only.

        ``effective_schema`` defaults to ``schema`` (an unattached state's effective
        schema IS its base), so a caller that never touches templates stays correct.
        """
        effective = schema if effective_schema is None else effective_schema
        async with (
            _pool(_settings()) as pool,
            pool.connection() as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "INSERT INTO state_declarations "
                "(name, description, schema, effective_schema, subject_kinds, default_subject_kind, "
                "retention_days, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, now()) "
                "ON CONFLICT (name) DO UPDATE SET description = EXCLUDED.description, "
                "schema = EXCLUDED.schema, effective_schema = EXCLUDED.effective_schema, "
                "subject_kinds = EXCLUDED.subject_kinds, default_subject_kind = EXCLUDED.default_subject_kind, "
                "retention_days = EXCLUDED.retention_days, updated_at = now(), "
                "version = nextval('state_catalog_versions')",
                (
                    name,
                    description,
                    Jsonb(schema),
                    Jsonb(effective),
                    Jsonb(list(subject_kinds)),
                    default_subject_kind,
                    retention_days,
                ),
            )

    async def upsert_declaration_guarded(
        self,
        name: str,
        description: str,
        schema: dict[str, Any],
        subject_kinds: list[str],
        default_subject_kind: str,
        retention_days: int | None,
        *,
        effective_schema: dict[str, Any],
        decide: Any,
        held_saves: Sequence[HeldPendingSave] = (),
        conn: AsyncConnection[Any] | None = None,
    ) -> list[HeldPendingSave]:
        """Guarded upsert, closing the narrowing check-then-act race in ONE txn.

        Locks the declaration row ``FOR UPDATE`` (blocking every ``apply_ops``'s
        ``FOR SHARE``, so no record can land mid-guard), reads the existing row, the
        per-kind record counts and the records the state's held saves write (``held_saves``,
        counted by the caller's drain) under that lock, then calls ``decide(existing_row |
        None, per_kind_counts, held_records)`` — awaited so the decision may resolve a by-id base
        schema under the lock — which raises to refuse (aborting the txn) — and finally performs
        the upsert. A save with unapplied records on the state that is not among ``held_saves``
        was written since the drain: the re-declare is refused. Returns the held saves still
        outstanding under the lock. With ``conn`` the write runs on the caller's transaction.
        """
        if conn is not None:
            async with conn.cursor(row_factory=dict_row) as cur:
                return await self._guarded_upsert(
                    cur,
                    name,
                    description,
                    schema,
                    subject_kinds,
                    default_subject_kind,
                    retention_days,
                    effective_schema=effective_schema,
                    decide=decide,
                    held_saves=held_saves,
                )
        async with (
            _pool(_settings()) as pool,
            pool.connection() as own,
            own.transaction(),
            own.cursor(row_factory=dict_row) as cur,
        ):
            return await self._guarded_upsert(
                cur,
                name,
                description,
                schema,
                subject_kinds,
                default_subject_kind,
                retention_days,
                effective_schema=effective_schema,
                decide=decide,
                held_saves=held_saves,
            )

    async def _guarded_upsert(
        self,
        cur: Any,
        name: str,
        description: str,
        schema: dict[str, Any],
        subject_kinds: list[str],
        default_subject_kind: str,
        retention_days: int | None,
        *,
        effective_schema: dict[str, Any],
        decide: Any,
        held_saves: Sequence[HeldPendingSave],
    ) -> list[HeldPendingSave]:
        """The guarded upsert's body on ``cur``, inside a transaction (:meth:`upsert_declaration_guarded`)."""
        await cur.execute(
            "SELECT schema, effective_schema, subject_kinds, default_subject_kind FROM state_declarations "
            "WHERE name = %s FOR UPDATE",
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
        held, held_records = await self._held_under_lock(cur, name, held_saves)
        outcome = decide(existing, per_kind, held_records)  # raises to refuse — the txn aborts
        # ``decide`` may be sync or async (the declaration door's decision resolves a by-id
        # base schema under this lock); await it only when it returns an awaitable.
        if inspect.isawaitable(outcome):
            await outcome
        await cur.execute(
            "INSERT INTO state_declarations "
            "(name, description, schema, effective_schema, subject_kinds, default_subject_kind, "
            "retention_days, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, now()) "
            "ON CONFLICT (name) DO UPDATE SET description = EXCLUDED.description, "
            "schema = EXCLUDED.schema, effective_schema = EXCLUDED.effective_schema, "
            "subject_kinds = EXCLUDED.subject_kinds, default_subject_kind = EXCLUDED.default_subject_kind, "
            "retention_days = EXCLUDED.retention_days, updated_at = now(), "
            "version = nextval('state_catalog_versions')",
            (
                name,
                description,
                Jsonb(schema),
                Jsonb(effective_schema),
                Jsonb(list(subject_kinds)),
                default_subject_kind,
                retention_days,
            ),
        )
        return held

    @staticmethod
    async def _held_under_lock(
        cur: Any, name: str, held_saves: Sequence[HeldPendingSave]
    ) -> tuple[list[HeldPendingSave], list[HeldRecord]]:
        """The state's held saves still outstanding, and the records they write — read under the guard's lock."""
        await cur.execute(
            f"SELECT id, subjects FROM state_outbox WHERE states @> ARRAY[%s]::text[] AND {UNAPPLIED} ORDER BY id",  # noqa: S608 constant status predicates, no input
            (name,),
        )
        rows = list(await cur.fetchall())
        known = {int(h.save_id): h for h in held_saves}
        written_since = [int(row["id"]) for row in rows if int(row["id"]) not in known]
        if written_since:
            raise DeclarationInUseError(
                f"state {name!r} has pending save(s) {written_since} written while it was re-declared; "
                f"retry the re-declare"
            )
        held: list[HeldPendingSave] = []
        records: list[HeldRecord] = []
        for row in rows:
            save = known[int(row["id"])]
            held.append(save)
            for entry in row["subjects"]:
                staged = OutboxSubject.model_validate(entry)
                if staged.state == name and staged.projected is not None:
                    records.append(
                        HeldRecord(
                            save_id=save.save_id,
                            held_by=save.held_by,
                            subject=staged.canonical,
                            document=staged.projected,
                        )
                    )
        return held, records

    async def delete_declaration(self, name: str) -> bool:
        """Delete a state with its records, attachments, aliases and write ledger in ONE txn under the lock.

        ``False`` when no declaration exists (nothing deleted). The consumer-binding refusal
        is the service's (it consults the registered consumer listers before calling this).
        """
        async with (
            _pool(_settings()) as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute("SELECT name FROM state_declarations WHERE name = %s FOR UPDATE", (name,))
            if await cur.fetchone() is None:
                return False
            await cur.execute("DELETE FROM state_writes WHERE state = %s", (name,))
            await cur.execute("DELETE FROM state_subject_aliases WHERE state = %s", (name,))
            await cur.execute("DELETE FROM state_records WHERE state = %s", (name,))
            await cur.execute("DELETE FROM state_attachments WHERE state = %s", (name,))
            await cur.execute("DELETE FROM state_declarations WHERE name = %s", (name,))
            return True

    async def count_records(self, state: str) -> int:
        async with (
            _pool(_settings()) as pool,
            read_connection(pool) as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute("SELECT count(*) AS n FROM state_records WHERE state = %s", (state,))
            row = await cur.fetchone()
            return 0 if row is None else int(row["n"])

    async def count_records_for_targets(self, target_kind: str, target_names: Sequence[str]) -> dict[str, int]:
        """Records addressed under each conversation target ``(target_kind, <name>)`` across every state.

        One count per name in ``target_names`` that has records; a name with none is absent.
        The rename referee's evidence that renaming those ``tool`` targets would strand their
        subject records.
        """
        async with (
            _pool(_settings()) as pool,
            read_connection(pool) as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                "SELECT target_name, count(*) AS n FROM state_records "
                "WHERE target_kind = %s AND target_name = ANY(%s) GROUP BY target_name",
                (target_kind, list(target_names)),
            )
            return {row["target_name"]: int(row["n"]) for row in await cur.fetchall()}

    async def field_stats(self, state: str) -> tuple[int, dict[str, int], dict[str, int]]:
        """``(record_count, per_field, per_kind)`` for the listing/stats dialog.

        A top-level key is present in ``data`` only while it holds data, so a per-key count
        IS the count of records holding that field; ``per_kind`` counts records by subject
        kind.
        """
        async with (
            _pool(_settings()) as pool,
            read_connection(pool) as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute("SELECT count(*) AS n FROM state_records WHERE state = %s", (state,))
            count_row = await cur.fetchone()
            records = 0 if count_row is None else int(count_row["n"])
            await cur.execute(
                "SELECT key, count(*) AS n FROM state_records, jsonb_object_keys(data) AS key "
                "WHERE state = %s GROUP BY key",
                (state,),
            )
            per_field = {row["key"]: int(row["n"]) for row in await cur.fetchall()}
            await cur.execute(
                "SELECT subject_kind, count(*) AS n FROM state_records WHERE state = %s GROUP BY subject_kind",
                (state,),
            )
            per_kind = {row["subject_kind"]: int(row["n"]) for row in await cur.fetchall()}
            return records, per_field, per_kind
