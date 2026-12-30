"""The ``state_declarations`` table — reads, the upsert, the version probes, and record counts/field stats.

Every write to a declaration row draws its ``version`` from the ``state_catalog_versions`` sequence in the
statement that changes it, so a version never repeats for a name, even across a delete and a re-create, and a
reader keyed on the version it read never serves a derived artifact across a change.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from typing import Any, Final, LiteralString, NamedTuple

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Json, Jsonb
from tai42_contract.states.ownership import StateOwnership, StateTemplateOwnership
from tai42_kit.clients.impl.postgres import read_connection

from .base import _StoreBase
from .configuration_write import configuration_write, library_changed
from .connection import _pool, _settings
from .held_saves import held_under_lock, uncounted_saves_refusal

_DECLARATION_COLUMNS: Final[LiteralString] = (
    "name, description, schema, effective_schema, subject_kinds, default_subject_kind, "
    "retention_days, updated_at, version, ownership"
)

# Every attachment on one state with the attached template's version, stored body, stored program texts and
# ownership, each NULL where no template stands under the name.
_ATTACHMENT_ROWS = (
    "SELECT m.template, m.path, m.parameters, m.declarations, mo.version AS template_version, mo.body, "
    "mo.programs, mo.ownership AS template_ownership "
    "FROM state_attachments m LEFT JOIN state_templates mo ON mo.name = m.template "
    "WHERE m.state = %s ORDER BY m.template"
)


class DeclarationScalars(NamedTuple):
    """What a record door reads of a declaration: never its schemas."""

    version: int
    subject_kinds: list[str]
    default_subject_kind: str
    ownership: StateOwnership


def _declaration(row: dict[str, Any]) -> dict[str, Any]:
    """The declaration ``row`` as its readers take it, its ``ownership`` a :class:`StateOwnership`."""
    return {**row, "ownership": StateOwnership.model_validate(row["ownership"])}


def _attachment(row: dict[str, Any]) -> dict[str, Any]:
    """The attachment ``row`` as its readers take it, its ``template_ownership`` a record or ``None``."""
    ownership = row["template_ownership"]
    return {
        **row,
        "template_ownership": None if ownership is None else StateTemplateOwnership.model_validate(ownership),
    }


class _DeclarationStore(_StoreBase):
    """The ``state_declarations`` table + its record counts and per-field/per-kind stats."""

    async def get_declaration(self, name: str) -> dict[str, Any] | None:
        async with (
            _pool(_settings()) as pool,
            read_connection(pool) as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                f"SELECT {_DECLARATION_COLUMNS} FROM state_declarations WHERE name = %s",  # noqa: S608 constant column list, no input
                (name,),
            )
            row = await cur.fetchone()
            return None if row is None else _declaration(row)

    async def list_declarations(self) -> list[dict[str, Any]]:
        async with (
            _pool(_settings()) as pool,
            read_connection(pool) as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(f"SELECT {_DECLARATION_COLUMNS} FROM state_declarations ORDER BY name")  # noqa: S608 constant column list, no input
            return [_declaration(row) for row in await cur.fetchall()]

    async def list_declaration_ownership(self) -> list[tuple[str, StateOwnership]]:
        """Every declared name and its ownership, in name order."""
        async with self._read_cursor(None) as cur:
            await cur.execute("SELECT name, ownership FROM state_declarations ORDER BY name")
            return [(row["name"], StateOwnership.model_validate(row["ownership"])) for row in await cur.fetchall()]

    async def write_declaration_ownership(self, name: str, ownership: StateOwnership) -> bool:
        """Store ``name``'s ownership; ``False`` when it is not declared."""
        async with self._write_cursor(None) as cur:
            await cur.execute(
                "UPDATE state_declarations SET ownership = %s, version = nextval('state_catalog_versions') "
                "WHERE name = %s",
                (Jsonb(ownership.model_dump(mode="json")), name),
            )
            library_changed()
            return cur.rowcount > 0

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
    ) -> DeclarationScalars | None:
        """The narrow read of a declaration a record door's checks need, or ``None`` when undeclared."""
        async with self._read_cursor(conn) as cur:
            await cur.execute(
                "SELECT version, subject_kinds, default_subject_kind, ownership FROM state_declarations "
                "WHERE name = %s",
                (name,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            return DeclarationScalars(
                version=int(row["version"]),
                subject_kinds=list(row["subject_kinds"]),
                default_subject_kind=row["default_subject_kind"],
                ownership=StateOwnership.model_validate(row["ownership"]),
            )

    async def read_state_entry_rows(
        self, cur: Any, state: str
    ) -> tuple[StateOwnership, dict[str, Any], list[dict[str, Any]]]:
        """``(ownership, effective_schema, attachment rows)`` of a declared state, on the caller's transaction."""
        await cur.execute("SELECT ownership, effective_schema FROM state_declarations WHERE name = %s", (state,))
        row = await cur.fetchone()
        if row is None:
            raise AssertionError("the caller holds the declaration row lock")
        await cur.execute(_ATTACHMENT_ROWS, (state,))
        attachments = [_attachment(one) for one in await cur.fetchall()]
        return StateOwnership.model_validate(row["ownership"]), row["effective_schema"], attachments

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
                f"SELECT {_DECLARATION_COLUMNS} FROM state_declarations WHERE name = %s FOR SHARE",  # noqa: S608 constant column list, no input
                (state,),
            )
            row = await cur.fetchone()
            if row is None:
                return None, []
            await cur.execute(_ATTACHMENT_ROWS, (state,))
            return _declaration(row), [_attachment(one) for one in await cur.fetchall()]

    async def lock_declarations(self, names: list[str], *, conn: AsyncConnection[Any]) -> None:
        """Take each named declaration row ``FOR UPDATE`` on the caller's transaction, in sorted name order."""
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT name FROM state_declarations WHERE name = ANY(%s) ORDER BY name FOR UPDATE",
                (sorted(set(names)),),
            )
            await cur.fetchall()

    @staticmethod
    async def _share_declarations(cur: Any, names: Iterable[str]) -> set[str]:
        """Lock each named declaration row ``FOR SHARE`` on the caller's transaction, by name; those that stand."""
        await cur.execute(
            "SELECT name FROM state_declarations WHERE name = ANY(%s) ORDER BY name FOR SHARE", (sorted(set(names)),)
        )
        return {row["name"] for row in await cur.fetchall()}

    async def restamp_attached(self, templates: Sequence[str], *, conn: AsyncConnection[Any]) -> None:
        """Stamp a new ``version`` on every declaration one of ``templates`` is attached on.

        The write of the templates' rows comes first on ``conn``: an attach waits for it, so none is missed. The
        commit evicts the jq library, which holds the attached templates' functions.
        """
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE state_declarations SET version = nextval('state_catalog_versions') "
                "WHERE name IN (SELECT state FROM state_attachments WHERE template = ANY(%s))",
                (list(templates),),
            )
            if cur.rowcount:
                library_changed()

    async def upsert_declaration(
        self,
        name: str,
        description: str,
        schema: dict[str, Any],
        subject_kinds: list[str],
        default_subject_kind: str,
        retention_days: int | None,
        effective_schema: dict[str, Any] | None = None,
        *,
        ownership: StateOwnership,
    ) -> None:
        """The bare declaration upsert — no guard.

        Service-level writes go through the guarded schema change; this raw op backs tests only.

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
                "retention_days, ownership, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now()) "
                "ON CONFLICT (name) DO UPDATE SET description = EXCLUDED.description, "
                "schema = EXCLUDED.schema, effective_schema = EXCLUDED.effective_schema, "
                "subject_kinds = EXCLUDED.subject_kinds, default_subject_kind = EXCLUDED.default_subject_kind, "
                "retention_days = EXCLUDED.retention_days, ownership = EXCLUDED.ownership, updated_at = now(), "
                "version = nextval('state_catalog_versions')",
                (
                    name,
                    description,
                    Json(schema),
                    Json(effective),
                    Jsonb(list(subject_kinds)),
                    default_subject_kind,
                    retention_days,
                    Jsonb(ownership.model_dump(mode="json")),
                ),
            )

    async def upsert_declaration_row(
        self,
        name: str,
        description: str,
        schema: dict[str, Any],
        subject_kinds: list[str],
        default_subject_kind: str,
        retention_days: int | None,
        *,
        effective_schema: dict[str, Any],
        ownership: StateOwnership,
        conn: AsyncConnection[Any],
    ) -> None:
        """Write a declaration's own columns on the caller's guarded schema change.

        ``ownership`` is the one the row holds after the write, a create's and an existing row's alike.

        ``effective_schema`` fills the row a create inserts; an existing row keeps its own, and its
        ``version``: :meth:`~tai42_skeleton.states.store.schema_change._SchemaChangeStore.change_declaration_guarded`
        stamps both.
        """
        async with self._write_cursor(conn) as cur:
            await cur.execute(
                "INSERT INTO state_declarations "
                "(name, description, schema, effective_schema, subject_kinds, default_subject_kind, "
                "retention_days, ownership, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now()) "
                "ON CONFLICT (name) DO UPDATE SET description = EXCLUDED.description, "
                "schema = EXCLUDED.schema, "
                "subject_kinds = EXCLUDED.subject_kinds, default_subject_kind = EXCLUDED.default_subject_kind, "
                "retention_days = EXCLUDED.retention_days, ownership = EXCLUDED.ownership",
                (
                    name,
                    description,
                    Json(schema),
                    Json(effective_schema),
                    Jsonb(list(subject_kinds)),
                    default_subject_kind,
                    retention_days,
                    Jsonb(ownership.model_dump(mode="json")),
                ),
            )

    async def delete_declaration(self, name: str) -> bool:
        """Delete a state and everything keyed by its name in ONE locked txn.

        ``False`` when no declaration exists (nothing deleted). The caller has applied the state's
        pending saves; one that drain did not count refuses the delete. The consumer-binding refusal
        is the service's (it consults the registered consumer listers before calling this).
        """
        async with (
            configuration_write(),
            _pool(_settings()) as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute("SELECT name FROM state_declarations WHERE name = %s FOR UPDATE", (name,))
            if await cur.fetchone() is None:
                return False
            held = await held_under_lock(cur, name, ())
            if held.uncounted:
                raise uncounted_saves_refusal(name, held, act="delete")
            await self._delete_declared(cur, name)
            return True

    async def remove_declarations(self, names: Collection[str]) -> None:
        """Delete each state of ``names`` that stands, whatever holds it, in ONE locked txn.

        Each goes as :meth:`delete_declaration` deletes one, its unapplied pending saves refusing nothing.
        """
        doomed = sorted(set(names))
        async with self.begin() as conn, conn.cursor(row_factory=dict_row) as cur:
            await self.lock_declarations(doomed, conn=conn)
            for name in doomed:
                await self._delete_declared(cur, name)
            library_changed()

    async def _delete_declared(self, cur: Any, name: str) -> None:
        """Delete the locked declaration ``name`` and everything keyed by its name, its part of every pending save too.

        A save that failed or whose records are unapplied goes with the last state it names; one whose calls are
        still to run stays.
        """
        await cur.execute("DELETE FROM state_writes WHERE state = %s", (name,))
        await cur.execute("DELETE FROM state_applied_ops WHERE state = %s", (name,))
        await cur.execute("DELETE FROM state_migrations WHERE state = %s", (name,))
        await cur.execute("DELETE FROM state_subject_aliases WHERE state = %s", (name,))
        await cur.execute("DELETE FROM state_records WHERE state = %s", (name,))
        await cur.execute("DELETE FROM state_attachments WHERE state = %s", (name,))
        if cur.rowcount:
            library_changed()
        await cur.execute("DELETE FROM state_declarations WHERE name = %s", (name,))
        await self._outbox_take_state(cur, name)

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
        kind, by kind name.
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
                "SELECT key, count(*) AS n FROM state_records, json_object_keys(data) AS key "
                "WHERE state = %s GROUP BY key",
                (state,),
            )
            per_field = {row["key"]: int(row["n"]) for row in await cur.fetchall()}
            await cur.execute(
                "SELECT subject_kind, count(*) AS n FROM state_records WHERE state = %s "
                "GROUP BY subject_kind ORDER BY subject_kind",
                (state,),
            )
            per_kind = {row["subject_kind"]: int(row["n"]) for row in await cur.fetchall()}
            return records, per_field, per_kind
