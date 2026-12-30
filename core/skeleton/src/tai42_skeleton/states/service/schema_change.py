"""Admit and apply a change of a declaration's effective schema over the records stored under it.

Every door that recomposes a state's effective schema comes here with the schema, what it calls its change and the
row it writes: :meth:`_SchemaChangeMixin.apply_schema_change` judges the change under the declaration's lock by the
kit's rules (:mod:`tai42_kit.states.schema_change_rules`) and the store writes it. While records exist a changed
schema may narrow nothing and every record must fit it; a change that carries a migration rewrites the records
instead of refusing for them.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from typing import Any

from psycopg import AsyncConnection
from tai42_contract.states.errors import (
    DeclarationInUseError,
    StateNotFoundError,
    ValueValidationError,
)
from tai42_contract.states.migration import StateMigration
from tai42_contract.states.models import StateSubject, WriteOrigin
from tai42_contract.states.pending import HeldPendingSave
from tai42_kit.states.record_validation import validate_document
from tai42_kit.states.schema_change_rules import SchemaChange, record_place, refuse_for_record
from tai42_kit.states.schema_narrowing import canonical
from tai42_kit.utils.data.json_schema_util import schema_validator

from tai42_skeleton.states.outbox.drain import held_subjects
from tai42_skeleton.states.outbox.models import HeldRecord
from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.migration import (
    WHOLE_DOCUMENT,
    ProgramBinding,
    nothing_to_migrate,
    record_migrator,
)
from tai42_skeleton.states.store.held_saves import HeldUnderLock, uncounted_saves_refusal
from tai42_skeleton.states.store.migrations import RecordMigration
from tai42_skeleton.states.store.schema_change import ChangedDeclaration, Decide, WriteRow

logger = logging.getLogger(__name__)

# A door's own refusal over the stored row, its record counts per subject kind and the held saves.
type DoorCheck = Callable[[dict[str, Any], dict[str, int], HeldUnderLock], None]


class _SchemaChangeMixin(_StatesServiceBase):
    async def apply_schema_change(
        self,
        change: SchemaChange,
        *,
        write_row: WriteRow | None = None,
        held_saves: list[HeldPendingSave],
        migration: StateMigration | None = None,
        binding: ProgramBinding = WHOLE_DOCUMENT,
        origin: WriteOrigin | None = None,
        creates: bool = False,
        check: DoorCheck | None = None,
        conn: AsyncConnection[Any] | None = None,
    ) -> ChangedDeclaration:
        """Judge ``change`` over the stored records and write it with ``write_row``, in one transaction.

        ``write_row`` is ``None`` where ``conn`` wrote the row the change comes of, an attached template's.

        The caller has drained the state, ``held_saves`` being what that drain counted, and composed the schema
        under the attachments lock it still holds. With records stored, a schema that narrows the stored one
        (:meth:`SchemaChange.refuse_lost_fields`), that loses a value a record holds
        (:meth:`SchemaChange.refuse_lost_value`) or that a record does not fit raises :class:`SchemaNarrowsError`;
        a held save whose document it refuses raises :class:`DeclarationInUseError`.
        ``migration`` lifts the three over the records: each record is rewritten by its program, read through
        ``binding``, and the first failure raises
        :class:`~tai42_contract.states.errors.MigrationFailedError` with nothing changed; any held
        save refuses it, since the save's write is authored in the old shape. Each rewritten record's ledger row is
        completed from ``origin``. An unchanged schema is judged over nothing.

        ``creates`` admits an undeclared state, which ``write_row`` then declares; ``check`` is the door's own
        refusal, judged with the others. With ``conn`` all of it joins the caller's transaction.
        """
        if migration is not None and held_saves:
            raise _held_refuses_migration(change.state, held_saves)
        saved = await self._store.change_declaration_guarded(
            change.state,
            effective_schema=change.effective_schema,
            decide=change_decision(change, held_saves, migrating=migration is not None, creates=creates, check=check),
            write_row=write_row,
            held_saves=held_saves,
            migration=None
            if migration is None
            else RecordMigration(
                program=migration.program,
                migrate=record_migrator(
                    change.state, migration, change.effective_schema, binding=binding, extra=change.extra
                ),
                origin=self._complete_origin(origin or WriteOrigin()),
                template=change.template,
                path=change.path,
            ),
            conn=conn,
        )
        if saved.held:
            subjects = held_subjects(saved.held)
            logger.warning(
                "states: %s of state %r accepted with %d subject(s) held by pending save(s) %s: %s",
                change.act,
                change.state,
                len(subjects),
                sorted({h.held_by for h in saved.held}),
                subjects,
            )
        return saved


def change_decision(
    change: SchemaChange,
    held_saves: list[HeldPendingSave],
    *,
    migrating: bool,
    creates: bool,
    check: DoorCheck | None,
) -> Decide:
    """The decision the store runs under the declaration lock: raises to refuse ``change``."""

    async def decide(
        existing: dict[str, Any] | None,
        per_kind: dict[str, int],
        held: HeldUnderLock,
        records: AsyncIterator[dict[str, Any]],
    ) -> None:
        if existing is None:
            if migrating:
                raise nothing_to_migrate(change.state)
            if not creates:
                raise StateNotFoundError(f"no state declared as {change.state!r}")
            return
        changed = canonical(existing["effective_schema"]) != canonical(change.effective_schema)
        if held.uncounted and (changed or migrating or check is not None):
            raise uncounted_saves_refusal(change.state, held, act=change.act)
        judged = changed and bool(per_kind) and not migrating
        if judged:
            change.refuse_lost_fields(existing["effective_schema"])
        if check is not None:
            check(existing, per_kind, held)
        if judged:
            await _refuse_for_records(change, records)
        if changed:
            _refuse_for_held(change, held, held_saves)

    return decide


def _held_refuses_migration(state: str, held_saves: list[HeldPendingSave]) -> DeclarationInUseError:
    """The refusal of a migration while a save is held: its write is authored in the shape the migration leaves."""
    return DeclarationInUseError(
        f"state {state!r} has held pending save(s) {sorted(h.save_id for h in held_saves)} written in its current "
        f"shape; retry or discard them before migrating the state",
        extra={"held": [h.model_dump(mode="json") for h in held_saves]},
    )


async def _refuse_for_records(change: SchemaChange, records: AsyncIterator[dict[str, Any]]) -> None:
    """Refuse a change that loses a value of a stored record or whose schema it does not fit, naming the first such."""
    validator = schema_validator(change.effective_schema)
    async for row in records:
        place = record_place(row["target_kind"], row["target_name"], row["subject_kind"], row["subject_key"])
        refuse_for_record(change, validator, place, row["data"])


def _refuse_for_held(change: SchemaChange, held: HeldUnderLock, held_saves: list[HeldPendingSave]) -> None:
    """Refuse a change under which a held save's apply would fail: its schema refuses the save's document."""
    validator = schema_validator(change.effective_schema)
    refused: list[tuple[HeldRecord, ValueValidationError]] = []
    for record in held.records:
        try:
            validate_document(validator, record.document)
        except ValueValidationError as exc:
            refused.append((record, exc))
    if refused:
        ids = sorted({record.save_id for record, _exc in refused})
        first, exc = refused[0]
        raise DeclarationInUseError(
            f"state {change.state!r} has held pending save(s) {ids} whose document the schema of the "
            f"{change.act} refuses (save {first.save_id}, subject {subject_text(first.subject)}: {exc}); "
            f"widen the schema so the held save(s) validate, or discard them",
            extra={"held": held_extra(held_saves, ids)},
        ) from exc


def held_extra(held_saves: list[HeldPendingSave], save_ids: list[str]) -> list[dict[str, Any]]:
    """The held saves named by ``save_ids``, as a refusal carries them."""
    by_id = {h.save_id: h for h in held_saves}
    return [by_id[i].model_dump(mode="json") for i in save_ids if i in by_id]


def subject_text(subject: StateSubject) -> str:
    """A subject as a refusal names it."""
    return f"{subject.kind}/{subject.key}"
