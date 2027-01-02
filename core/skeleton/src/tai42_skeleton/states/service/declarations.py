"""The state-declaration lifecycle: list, get, create/re-declare, delete, and stats.

While records exist a re-declare accepts only a schema that narrows nothing and that every record
fits, and refuses removing a subject kind still present in records; ``retention_days`` is
metadata, never gated. A re-declare that carries a migration rewrites every record into the new
shape instead of refusing for it.
"""

from __future__ import annotations

from time import monotonic
from typing import Any

from psycopg import AsyncConnection
from tai42_contract.ownership import OwnershipAct
from tai42_contract.states.errors import DeclarationInUseError, ValueValidationError
from tai42_contract.states.migration import StateMigration
from tai42_contract.states.models import StateDeclaration, WriteOrigin
from tai42_contract.states.ownership import STATE_KIND, StateOwnership
from tai42_contract.states.pending import HeldPendingSave, StateDeclarationSaved
from tai42_contract.template import TemplatedText
from tai42_kit.states.schema_change_rules import SchemaChange
from tai42_kit.states.schema_rules import validate_schema
from tai42_kit.states.template_refs import declaration_template_refs

from tai42_skeleton.ownership.check import records_in_reach
from tai42_skeleton.ownership.owner_write import owners_upsert, owners_write
from tai42_skeleton.states.db import states_settings
from tai42_skeleton.states.outbox.drain import drain_state
from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.catalog import StateEntry, served_row
from tai42_skeleton.states.service.gate import absent_state
from tai42_skeleton.states.service.migration import check_given_migration, giver_view, nothing_to_migrate
from tai42_skeleton.states.service.rows import _resolve_state_schema, _row_to_declaration, shown_ownership
from tai42_skeleton.states.service.schema_change import DoorCheck, held_extra, subject_text
from tai42_skeleton.states.store.held_saves import HeldUnderLock
from tai42_skeleton.states.store.schema_change import ChangedDeclaration
from tai42_skeleton.storage.references import assert_templates_usable


class _DeclarationMixin(_StatesServiceBase):
    async def _declared_entries(self) -> list[tuple[str, StateEntry]]:
        rows = await self._store.list_declarations()
        entries = [
            (row["name"], await self._catalog.catalog_entry_at(row["name"], int(row["version"]))) for row in rows
        ]
        # An entry is absent for a state deleted between the list and its read.
        return [(name, entry) for name, entry in entries if entry is not None]

    async def list_declarations(self) -> list[StateDeclaration]:
        """Every declared state, whoever asks."""
        self._ensure_available()
        return [_served_declaration(entry) for _name, entry in await self._declared_entries()]

    async def declarations_in_reach(self) -> list[StateDeclaration]:
        """The declared states the acting principal reads."""
        return [_served_declaration(entry) for entry in await self._entries_in_reach()]

    async def served_declarations(self) -> list[dict[str, Any]]:
        """The declared states the acting principal reads, each with its ownership fields."""
        return [
            {**_served_declaration(entry).model_dump(mode="json"), **shown_ownership(entry.ownership)}
            for entry in await self._entries_in_reach()
        ]

    async def _entries_in_reach(self) -> list[StateEntry]:
        self._ensure_available()
        entries = await self._declared_entries()
        reached = await records_in_reach((entry, entry.ownership) for _name, entry in entries)
        return [entry for entry, _ownership in reached]

    async def get_declaration(self, name: str) -> StateDeclaration:
        """The declaration from the catalog snapshot after one ``SELECT version`` probe, once its READ is asked."""
        self._ensure_available()
        return _served_declaration(await self._asked_entry(name, OwnershipAct.READ))

    async def _stored_ownership(self, name: str) -> StateOwnership | None:
        scalars = await self._store.declaration_scalars(name)
        return None if scalars is None else scalars.ownership

    async def ownership_of_state(self, name: str) -> StateOwnership:
        """The ownership of the state ``name``, whoever asks; an undeclared one is refused as one out of reach."""
        self._ensure_available()
        ownership = await self._stored_ownership(name)
        if ownership is None:
            raise absent_state(name)
        return ownership

    async def put_declaration(
        self, decl: StateDeclaration, *, migration: StateMigration | None = None, origin: WriteOrigin | None = None
    ) -> StateDeclarationSaved:
        """Create or re-declare a state.

        With records present, a re-declare is refused (:class:`SchemaNarrowsError`) when its
        effective schema narrows the stored one
        (:func:`~tai42_kit.states.schema_narrowing.narrowing_reasons`) or when a record does not
        fit it, and removing a subject kind still present in records raises
        :class:`DeclarationInUseError`. ``retention_days`` is metadata, not schema, so changing it
        alone is never gated. The state's pending saves are applied first. A re-declare that removes
        a subject kind a held save writes, or whose schema refuses the document a held save was
        staged with, raises :class:`DeclarationInUseError`; an accepted one names the held saves. A
        save of writes on a reply's outcome has no document before it is applied, so its apply
        judges what it writes. A ``schema`` given
        by an id the store lacks raises :class:`ValueValidationError` before any render.

        With ``migration`` the records are rewritten rather than refused for: under the same lock its
        program runs once per record, each result is validated against the new effective schema, and
        the first failure raises :class:`MigrationFailedError` with nothing changed. A removed subject
        kind is refused as above, and any held save refuses, since its write is authored in the old
        shape. Each rewritten record's ledger row is completed from ``origin`` (an omitted one carries
        no consumer provenance). An undeclared state, or a program that does not compile, raises
        :class:`MigrationProgramError` before anything is drained or locked.

        The effective schema is composed and stored under the attachments lock, so a concurrent
        attachment write neither misses the new base schema nor is lost to it. A re-declare asks the state's EDIT;
        a create is owned by the acting principal. The base schema renders with the right of the state's owner,
        the migration runs in the view of whoever gives it.
        """
        self._ensure_available()
        await assert_templates_usable(declaration_template_refs(decl), ValueValidationError)
        if decl.effective_schema is not None:
            raise ValueError("effective_schema is computed by the platform")
        if decl.regimes is not None:
            raise ValueError("regimes are computed by the platform")
        if decl.updated_at is not None:
            raise ValueError("updated_at is set by the platform")
        async with owners_upsert(STATE_KIND, decl.name, read=lambda: self._stored_ownership(decl.name)) as held:
            saved = await self._store_declaration(
                decl, held.record or StateOwnership(owner=held.owner), held.record is None, migration, origin
            )
        return StateDeclarationSaved(declaration=decl, version=saved.version, held=saved.held, migrated=saved.migrated)

    async def _store_declaration(
        self,
        decl: StateDeclaration,
        ownership: StateOwnership,
        creates: bool,
        migration: StateMigration | None,
        origin: WriteOrigin | None,
    ) -> ChangedDeclaration:
        """Judge and write ``decl``, its record held; ``creates`` when no state stands under its name."""
        if migration is not None and creates:
            raise nothing_to_migrate(decl.name)
        await check_given_migration(decl.name, migration)
        # The base ``schema`` is the ``TemplatedText | dict`` union: resolve it ONCE here — the
        # save-and-use door — to its schema dict for validation and effective composition. An
        # unfetchable by-id schema (or one that does not render to a JSON object) fails the save
        # loudly, naming the field, never a silently empty schema. The UNION is stored as-is
        # (baseline), so a read serves the by-id reference back.
        resolved_schema = await _resolve_state_schema(f"state {decl.name!r} schema", decl.schema_, ownership.owner)
        validate_schema(resolved_schema)
        stored_schema = decl.schema_.model_dump() if isinstance(decl.schema_, TemplatedText) else decl.schema_
        async with self.attachments_lock():
            effective_schema = await self._compose_effective(decl.name, resolved_schema)
            deadline = monotonic() + states_settings().outbox_drain_timeout_seconds
            held_saves = await drain_state(self, decl.name, deadline, held="count", scan="re-declare")

            async def write_row(conn: AsyncConnection[Any]) -> None:
                await self._store.upsert_declaration_row(
                    decl.name,
                    decl.description,
                    stored_schema,
                    decl.subject_kinds,
                    decl.default_subject_kind,
                    decl.retention_days,
                    effective_schema=effective_schema,
                    ownership=ownership,
                    conn=conn,
                )

            async with giver_view(migration):
                return await self.apply_schema_change(
                    SchemaChange(state=decl.name, effective_schema=effective_schema, act="re-declare"),
                    write_row=write_row,
                    held_saves=held_saves,
                    migration=migration,
                    origin=origin,
                    creates=True,
                    check=removed_kinds_check(decl, held_saves),
                )

    async def delete_declaration(self, name: str) -> None:
        """Delete a state with its records, attachments, aliases and migration history.

        Refuses while anything still holds it, whether or not the caller may open
        it, or for a save its drain did not count (:class:`DeclarationInUseError`). Runs under
        the attachments lock, so no binding save lands between the consumers' answer and the delete.
        """
        self._ensure_available()
        owned = owners_write(STATE_KIND, name, OwnershipAct.DELETE, read=lambda: self.ownership_of_state(name))
        async with owned, self.attachments_lock():
            # An unapplied save's writes of the state would be lost with it.
            deadline = monotonic() + states_settings().outbox_drain_timeout_seconds
            await drain_state(self, name, deadline, held="raise", scan="delete_declaration")
            consumers = (await self.holders_of(frozenset({name})))[name]
            if consumers:
                from tai42_skeleton.ownership.holders import holders_refusal

                refusal = await holders_refusal(
                    f"state {name!r} cannot be deleted", consumers, "remove those references first"
                )
                raise DeclarationInUseError(str(refusal), extra=refusal.extra)
            await self._store.delete_declaration(name)

    async def stats(self, name: str) -> dict[str, Any]:
        """``{records, per_field, per_kind, consumers}`` for the listing."""
        self._ensure_available()
        entry = await self._asked_entry(name, OwnershipAct.READ)
        deadline = monotonic() + states_settings().outbox_drain_timeout_seconds
        held = await drain_state(self, name, deadline, held="skip", scan="stats")
        records, per_field, per_kind = await self._store.field_stats(name)
        props = (await self._resolve_base_schema(entry)).get("properties", {})
        consumers = (await self.holders_of(frozenset({name})))[name]
        return {
            "records": records,
            "per_field": {f: per_field.get(f, 0) for f in props},
            "per_kind": per_kind,
            "consumers": len(consumers),
            "held": [h.model_dump(mode="json") for h in held],
        }


def removed_kinds_check(decl: StateDeclaration, held_saves: list[HeldPendingSave]) -> DoorCheck:
    """The refusal of a re-declare removing a subject kind that stored records, or a held save's, are under."""

    def check(existing: dict[str, Any], per_kind: dict[str, int], held: HeldUnderLock) -> None:
        removed = set(existing["subject_kinds"]) - set(decl.subject_kinds)
        in_use = sorted(k for k in removed if per_kind.get(k, 0) > 0)
        if in_use:
            raise DeclarationInUseError(
                f"state {decl.name!r} still has records under subject kind(s) {in_use}; erase them before "
                f"removing the kind(s)"
            )
        hit = [(save.save_id, s) for save in held.saves for s in save.subjects if s.kind in removed]
        if hit:
            ids = sorted({save_id for save_id, _ in hit})
            raise DeclarationInUseError(
                f"state {decl.name!r} has held pending save(s) {ids} writing subject kind(s) "
                f"{sorted({s.kind for _, s in hit})} (subjects {[subject_text(s) for _, s in hit]}); "
                f"keep the kind(s), or discard the save(s)",
                extra={"held": held_extra(held_saves, ids)},
            )

    return check


def _served_declaration(entry: StateEntry) -> StateDeclaration:
    """The served declaration of a catalog entry, built from deep copies of its JSON fields."""
    return _row_to_declaration(served_row(entry)).model_copy(update={"regimes": list(entry.served_regimes)})
