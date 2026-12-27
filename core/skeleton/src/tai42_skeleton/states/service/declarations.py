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
from tai42_contract.states.errors import DeclarationInUseError, StateNotFoundError, ValueValidationError
from tai42_contract.states.migration import StateMigration
from tai42_contract.states.models import StateDeclaration, WriteOrigin
from tai42_contract.states.pending import HeldPendingSave, StateDeclarationSaved
from tai42_contract.template import TemplatedText
from tai42_kit.states.schema_change_rules import SchemaChange
from tai42_kit.states.schema_rules import validate_schema
from tai42_kit.states.template_refs import declaration_template_refs

from tai42_skeleton.states.db import states_settings
from tai42_skeleton.states.outbox.drain import drain_state
from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.catalog import StateEntry, served_row
from tai42_skeleton.states.service.migration import check_migration_program, nothing_to_migrate
from tai42_skeleton.states.service.rows import _resolve_state_schema, _row_to_declaration
from tai42_skeleton.states.service.schema_change import DoorCheck, held_extra, subject_text
from tai42_skeleton.states.store.held_saves import HeldUnderLock
from tai42_skeleton.storage.references import assert_templates_usable


class _DeclarationMixin(_StatesServiceBase):
    async def list_declarations(self) -> list[StateDeclaration]:
        self._ensure_available()
        out: list[StateDeclaration] = []
        for row in await self._store.list_declarations():
            entry = await self._catalog.catalog_entry_at(row["name"], int(row["version"]))
            if entry is None:
                continue  # deleted between the list and this read
            out.append(_served_declaration(entry))
        return out

    async def get_declaration(self, name: str) -> StateDeclaration | None:
        """The declaration from the catalog snapshot after one ``SELECT version`` probe; ``None`` when undeclared."""
        self._ensure_available()
        entry = await self._catalog.catalog_entry(name)
        return None if entry is None else _served_declaration(entry)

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
        attachment write neither misses the new base schema nor is lost to it.
        """
        self._ensure_available()
        await assert_templates_usable(declaration_template_refs(decl), ValueValidationError)
        if decl.effective_schema is not None:
            raise ValueError("effective_schema is computed by the platform")
        if decl.regimes is not None:
            raise ValueError("regimes are computed by the platform")
        if decl.updated_at is not None:
            raise ValueError("updated_at is set by the platform")
        if migration is not None:
            if await self._store.declaration_version(decl.name) is None:
                raise nothing_to_migrate(decl.name)
            await check_migration_program(f"state {decl.name!r}", migration)
        # The base ``schema`` is the ``TemplatedText | dict`` union: resolve it ONCE here — the
        # save-and-use door — to its schema dict for validation and effective composition. An
        # unfetchable by-id schema (or one that does not render to a JSON object) fails the save
        # loudly, naming the field, never a silently empty schema. The UNION is stored as-is
        # (baseline), so a read serves the by-id reference back.
        resolved_schema = await _resolve_state_schema(f"state {decl.name!r} schema", decl.schema_)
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
                    conn=conn,
                )

            saved = await self.apply_schema_change(
                SchemaChange(state=decl.name, effective_schema=effective_schema, act="re-declare"),
                write_row=write_row,
                held_saves=held_saves,
                migration=migration,
                origin=origin,
                creates=True,
                check=removed_kinds_check(decl, held_saves),
            )
        return StateDeclarationSaved(declaration=decl, version=saved.version, held=saved.held, migrated=saved.migrated)

    async def delete_declaration(self, name: str) -> None:
        """Delete a state with its records, attachments, aliases and migration history.

        Refuses while a registered consumer still binds it, whether or not the caller may open
        it, or for a save its drain did not count (:class:`DeclarationInUseError`). Runs under
        the attachments lock, so no binding save lands between the consumers' answer and the delete.
        """
        self._ensure_available()
        if await self._store.declaration_version(name) is None:
            raise StateNotFoundError(f"no state declared as {name!r}")
        async with self.attachments_lock():
            # Deleting the state under a pending save would leave a save whose declaration is gone.
            deadline = monotonic() + states_settings().outbox_drain_timeout_seconds
            await drain_state(self, name, deadline, held="raise", scan="delete_declaration")
            consumers = await self.consumers(name)
            binders = [c for c in consumers if c.unavailable is None]
            if binders:
                from tai42_skeleton.states.consumer_view import consumer_label, consumers_view

                view = await consumers_view(binders)
                raise DeclarationInUseError(
                    f"state {name!r} is still bound by {', '.join(sorted(map(consumer_label, view.rows)))}"
                    f" — {view.clearing('remove the binding(s) first')}"
                )
            await self._store.delete_declaration(name)

    async def stats(self, name: str) -> dict[str, Any]:
        """``{records, per_field, per_kind, consumers}`` for the listing."""
        self._ensure_available()
        decl = await self._require_declaration(name)
        deadline = monotonic() + states_settings().outbox_drain_timeout_seconds
        held = await drain_state(self, name, deadline, held="skip", scan="stats")
        records, per_field, per_kind = await self._store.field_stats(name)
        props = (await _resolve_state_schema(f"state {name!r} schema", decl["schema"])).get("properties", {})
        consumers = await self.consumers(name)
        return {
            "records": records,
            "per_field": {f: per_field.get(f, 0) for f in props},
            "per_kind": per_kind,
            "consumers": len([c for c in consumers if c.unavailable is None]),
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
