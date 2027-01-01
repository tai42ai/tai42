"""The attach lifecycle, subject validation, effective-schema composition, and attach-value validation.

Attaching or re-declaring a template validates its path/parameters/declarations, runs every
registered attach validator over the composed effective schema, and recomposes the state's
effective schema; subject validation refuses a subject a state's declaration does not admit.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from time import monotonic
from typing import Any

from psycopg import AsyncConnection
from tai42_contract.app import tai42_app
from tai42_contract.jq_library import FunctionText
from tai42_contract.ownership import HeldNameGoneError, OwnershipAct, RecordOutOfReachError
from tai42_contract.states.errors import (
    AttachConflictError,
    StateNotFoundError,
    SubjectRefusedError,
)
from tai42_contract.states.migration import StateMigration
from tai42_contract.states.models import (
    PERSON_KIND,
    AttachBody,
    StateSubject,
    StateTemplateDocument,
    WriteOrigin,
)
from tai42_contract.states.ownership import STATE_TEMPLATE_KIND
from tai42_contract.states.pending import HeldPendingSave, StateAttached, StateDetached
from tai42_kit.ownership import held_name_gone
from tai42_kit.states.schema_change_rules import AttachmentTakenBack, SchemaChange
from tai42_kit.states.templates import (
    StateTemplate,
    compose_effective_schema,
    effective_parameters,
    regime_for,
    validate_attach_path,
    validate_attach_values,
)
from tai42_kit.utils.data.jq_library_provider import bound_view

from tai42_skeleton.ownership import check_act, check_principal_act
from tai42_skeleton.states.db import states_settings
from tai42_skeleton.states.outbox.drain import drain_state
from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.catalog import StateEntry, served_row
from tai42_skeleton.states.service.functions import (
    AttachedPrograms,
    SharedFunctionError,
    functions_in_worker,
    input_programs,
)
from tai42_skeleton.states.service.migration import check_given_migration, giver_view
from tai42_skeleton.states.service.rows import _resolve_state_schema, _row_to_declaration, shown_ownership
from tai42_skeleton.states.service.template_states import others_refuse, own_states
from tai42_skeleton.states.service.templates import stored_template
from tai42_skeleton.states.store.declarations import DeclarationScalars
from tai42_skeleton.template.stored_uses import held_by


@dataclass(frozen=True)
class _AttachAdmission:
    """An admitted attach: the programs it attaches, the change it makes, the template document its reconcilers see.

    ``template_id`` is the template record it is made to.
    """

    attached: AttachedPrograms
    change: SchemaChange
    template_doc: StateTemplateDocument
    template_id: str


def _deadline() -> float:
    return monotonic() + states_settings().outbox_drain_timeout_seconds


class _AttachmentMixin(_StatesServiceBase):
    async def _admit_subject(self, state: str, subject: StateSubject) -> DeclarationScalars:
        """Refuse a subject ``state`` does not admit, from one narrow declaration read; asks nothing of the caller.

        Returns what the read answered; an undeclared state raises :class:`StateNotFoundError`.
        """
        scalars = await self._store.declaration_scalars(state)
        if scalars is None:
            raise StateNotFoundError(f"no state declared as {state!r}")
        await self._validate_subject_admitted(scalars.subject_kinds, state, subject)
        return scalars

    async def _validate_subject_admitted(
        self, subject_kinds: list[str], state_name: str, subject: StateSubject, *, admit_erasing: bool = False
    ) -> None:
        """Refuse a subject the declared ``subject_kinds`` do not admit.

        An undeclared kind, or — for kind ``person`` — a person being erased
        (:class:`PersonErasingError`, unless ``admit_erasing``), an unknown person, or a person whose
        target does not match the subject's. ``admit_erasing`` is set only by the outbox apply's
        replay of a save admitted when it was written: it reads the person as the erase does, so a
        person whose row stands under its erase mark is admitted. The person store is reached
        through the conversations manager (``get_conversations_manager().persons``) ONLY on the
        ``person`` branch (it refuses with a 501 without the redis conversations backend), so no
        state of another kind is gated on redis. The write path calls this inside the record
        transaction, under the declaration ``FOR SHARE`` lock and the person gate, from the
        ``subject_kinds`` the locked declaration row returns — so the subject is refused without a
        second declaration read.
        """
        if subject.kind not in subject_kinds:
            raise SubjectRefusedError(
                f"subject kind {subject.kind!r} is not declared by state {state_name!r} "
                f"(declared kinds: {sorted(subject_kinds)})"
            )
        if subject.kind != PERSON_KIND:
            return
        await self._admit_person(subject, admit_erasing=admit_erasing)

    async def _validate_written_subject_admitted(
        self,
        subject_kinds: list[str],
        state_name: str,
        subject: StateSubject,
        canonical: StateSubject,
        *,
        admit_erasing: bool = False,
    ) -> None:
        """:meth:`_validate_subject_admitted` for a written subject, then the ``person`` it resolves to.

        ``canonical`` is the subject the write lands on through the alias table. When it is another
        subject of kind ``person``, the write changes that person's record, so the person is admitted
        as a direct write on it would be. The write path calls this under the person gates of both.
        """
        await self._validate_subject_admitted(subject_kinds, state_name, subject, admit_erasing=admit_erasing)
        if canonical != subject and canonical.kind == PERSON_KIND:
            await self._admit_person(canonical, admit_erasing=admit_erasing)

    async def _admit_person(self, subject: StateSubject, *, admit_erasing: bool = False) -> None:
        """Refuse a ``person`` subject being erased, unknown, or of another target than the subject's."""
        from tai42_skeleton.conversations.cache import get_conversations_manager
        from tai42_skeleton.conversations.persons import PersonErasingError

        persons = get_conversations_manager().persons
        person = await persons.get_by_id(subject.key, include_erasing=admit_erasing)
        if person is None:
            if not admit_erasing and await persons.is_erasing(subject.key):
                raise PersonErasingError(subject.key, "a state write on its subject")
            raise SubjectRefusedError(
                f"subject key {subject.key!r} of kind 'person' names no person in the identity store"
            )
        if person.target_kind != subject.target_kind or person.target_name != subject.target_name:
            raise SubjectRefusedError(
                f"person {subject.key!r} belongs to target {person.target_kind}/{person.target_name}, "
                f"not the subject's {subject.target_kind}/{subject.target_name}"
            )

    async def _admit_persons(self, subjects: list[StateSubject]) -> None:
        """:meth:`_admit_person` for each of the ``person`` subjects a gated write names."""
        for subject in subjects:
            await self._admit_person(subject)

    async def _refuse_erasing_persons(self, subjects: list[StateSubject]) -> None:
        """Refuse, with :class:`PersonErasingError`, any of the ``person`` subjects that is being erased.

        The check a write that admits nothing else makes under the person gate: a person with no row
        and no erase mark passes.
        """
        if not subjects:
            return
        from tai42_skeleton.conversations.cache import get_conversations_manager
        from tai42_skeleton.conversations.persons import PersonErasingError

        persons = get_conversations_manager().persons
        for subject in subjects:
            if await persons.get_by_id(subject.key) is None and await persons.is_erasing(subject.key):
                raise PersonErasingError(subject.key, "a state write on its subject")

    async def attach(
        self,
        state: str,
        template_name: str,
        body: AttachBody,
        *,
        origin: WriteOrigin | None = None,
    ) -> StateAttached:
        """Attach a template on a state.

        Validate path/parameters/declarations (+ check), run every registered attach validator
        over the composed effective schema, run every registered reconciler, then store the
        parameters as given and the recomposed effective schema through the guarded schema change
        (:meth:`apply_schema_change`), which refuses a schema the stored records do not fit unless
        ``body.migration`` rewrites them (``origin`` completes each rewrite's ledger row). The
        reconcilers and the attach write share ONE transaction, so a reconciler's record writes
        commit with the attach or roll back together with a refusal, and are judged with the rest.
        ``body.options`` is a per-operation directive bag passed to the reconcilers, never stored.
        The state's pending saves are applied first; the validators and reconcilers read the committed
        records of the subjects held by a failed save or by a reply's outcome, and the held saves are
        returned. The admission and the write run under the attachments lock, so what the validators
        judge cannot change before the write. Asks the state's EDIT and the template's USE. The migration
        runs in the view of whoever gives it.
        """
        self._ensure_available()
        options = dict(body.options or {})
        async with self.attachments_lock():
            entry = await self._asked_entry(state, OwnershipAct.EDIT)
            await check_given_migration(state, body.migration)
            held = await drain_state(self, state, _deadline(), held="count", scan="attach")
            admitted = await self._admit_attach(state, template_name, body, entry)
            attached = admitted.attached
            path = list(attached.path)

            async def write_row(conn: AsyncConnection[Any]) -> None:
                await self._store.upsert_attachment(
                    state,
                    template_name,
                    path,
                    dict(body.parameters or {}),
                    attached.declarations,
                    template_id=admitted.template_id,
                    conn=conn,
                )

            async with self._store.begin() as conn:
                await self._run_attach_reconcilers(
                    state,
                    admitted.template_doc,
                    "attach",
                    owner=attached.owner,
                    path=path,
                    parameters=attached.parameters,
                    previous_declarations=None,
                    new_declarations=attached.declarations,
                    options=options,
                    conn=conn,
                )
                async with giver_view(body.migration):
                    saved = await self.apply_schema_change(
                        admitted.change,
                        write_row=write_row,
                        held_saves=held,
                        migration=body.migration,
                        origin=origin,
                        conn=conn,
                    )
            return StateAttached(version=saved.version, held=saved.held, migrated=saved.migrated)

    async def check_attach(self, state: str, template_name: str, body: AttachBody) -> None:
        """Admit the attach :meth:`attach` would perform, without writing.

        The same asks, path, conflict, value, schema, migration-program and attach-validator refusals, raised
        the same way, and the refusal of a schema that narrows the stored one while records exist.
        Takes no lock and applies no pending save, so whether each record fits is judged by the attach.
        """
        self._ensure_available()
        entry = await self._asked_entry(state, OwnershipAct.EDIT)
        await check_given_migration(state, body.migration)
        admitted = await self._admit_attach(state, template_name, body, entry)
        if body.migration is None and await self._store.count_records(state):
            admitted.change.refuse_lost_fields(entry.effective_schema)

    async def functions_of_attach(self, state: str, template_name: str, body: AttachBody) -> list[FunctionText]:
        """The jq library functions :meth:`attach` would make, with the values they would carry, without writing.

        Refused as the attach is, up to the functions: its schema, its migration program and the attach validators are
        not judged. Takes no lock.
        """
        self._ensure_available()
        await self._asked_entry(state, OwnershipAct.EDIT)
        _template, _template_id, attached = await self._admit_attached_programs(state, template_name, body)
        return await functions_in_worker([attached])

    async def _admit_attach(
        self, state: str, template_name: str, body: AttachBody, entry: StateEntry
    ) -> _AttachAdmission:
        """Every refusal of attaching ``template_name`` on ``state``, whose entry is ``entry``, and what it writes."""
        template, template_id, attached = await self._admit_attached_programs(state, template_name, body)
        path = list(attached.path)
        existing = await self._entry_attachments(entry)
        effective = compose_effective_schema(
            await self._resolve_base_schema(entry),
            [*[(m, p, pa) for m, p, pa, _d in existing], (template, list(path), attached.parameters)],
        )
        template_doc = StateTemplateDocument.model_validate(template.to_document())
        await self._run_attach_validators(state, path, template_doc, attached.declarations, effective)
        change = SchemaChange(
            state=state,
            effective_schema=effective,
            act=f"attach of template {template_name!r}",
            template=template_name,
            path=path,
        )
        return _AttachAdmission(attached, change, template_doc, template_id)

    async def _admit_attached_programs(
        self, state: str, template_name: str, body: AttachBody
    ) -> tuple[StateTemplate, str, AttachedPrograms]:
        """The template of an attach, its record's id and the attachment stored, with every refusal they decide.

        One is a program of it that makes a jq function another attachment makes: both are named where every state
        that makes it is the caller's; else those of others are counted, and nothing the refusal carries names them.
        """
        path = list(body.path)
        parameters = dict(body.parameters or {})
        declarations = dict(body.declarations or {})
        row = await self._store.get_template(template_name)
        if row is None:
            raise RecordOutOfReachError(STATE_TEMPLATE_KIND, template_name)
        stored = stored_template(row)
        await check_act(stored.ownership, OwnershipAct.USE, name=template_name)
        owner = stored.ownership.owner
        template = await self._template_at(template_name, stored)
        validate_attach_path(path)
        if await self._store.get_attachment(state, template_name) is not None:
            raise AttachConflictError(
                f"template {template_name!r} is already attached on state {state!r} — detach it to change "
                f"path/parameters"
            )
        async with bound_view(owner):
            await self._validate_attach_values(template, parameters, declarations, owner)
        attached = AttachedPrograms(
            state=state,
            template=template_name,
            path=tuple(path),
            parameters=effective_parameters(template, parameters),
            declarations=declarations,
            programs=input_programs(stored.body.get("template_jq"), stored.programs),
            owner=owner,
        )
        try:
            await self._refuse_shared_functions([attached])
        except SharedFunctionError as exc:
            others = len(exc.states - await own_states(self._store, exc.states))
            text = others_refuse(template_name, f"attached on state {state}", others) if others else str(exc)
            raise AttachConflictError(text) from None
        return template, row["id"], attached

    async def update_attachment_declarations(
        self,
        state: str,
        template_name: str,
        declarations: dict[str, Any],
        *,
        options: dict[str, Any] | None = None,
    ) -> list[HeldPendingSave]:
        """Rewrite an attachment's declarations, which the effective schema does not depend on.

        Re-runs every registered attach validator and reconciler before the write. The reconcilers
        and the write share ONE transaction. ``options`` is a per-operation directive bag
        passed to the reconcilers, never stored; the platform's own reads its ``close`` key, the
        close input that closes the records the new declarations orphan. The state's pending saves
        are applied first; the saves held by a failed save or by a reply's outcome are returned.
        Runs under the attachments lock. Asks the state's EDIT, and the template's USE of the state's owner.
        """
        self._ensure_available()
        declarations = dict(declarations or {})
        options = dict(options or {})
        async with self.attachments_lock():
            entry = await self._asked_entry(state, OwnershipAct.EDIT)
            row = next((a for a in entry.attachments if a.template == template_name), None)
            if row is None:
                raise StateNotFoundError(f"template {template_name!r} is not attached on state {state!r}")
            if row.attached is None:
                raise HeldNameGoneError(held_name_gone(STATE_TEMPLATE_KIND.noun.one, template_name))
            await check_principal_act(
                entry.ownership.owner, row.attached.ownership, OwnershipAct.USE, name=template_name
            )
            owner = row.attached.ownership.owner
            held = await drain_state(self, state, _deadline(), held="count", scan="update_attachment_declarations")
            template = await self._template_at(template_name, row.attached)
            parameters = copy.deepcopy(row.parameters)
            async with bound_view(owner):
                await self._validate_attach_values(template, parameters, declarations, owner)
            effective = await self._compose_effective(state, await self._resolve_base_schema(entry))
            template_doc = StateTemplateDocument.model_validate(template.to_document())
            path = list(row.path)
            await self._run_attach_validators(state, path, template_doc, declarations, effective)

            async def write_row(conn: AsyncConnection[Any]) -> None:
                await self._store.update_attachment_declarations(state, template_name, declarations, conn=conn)

            async with self._store.begin() as conn:
                await self._run_attach_reconcilers(
                    state,
                    template_doc,
                    "update_declarations",
                    owner=owner,
                    path=path,
                    parameters=effective_parameters(template, parameters),
                    previous_declarations=copy.deepcopy(row.declarations),
                    new_declarations=declarations,
                    options=options,
                    conn=conn,
                )
                saved = await self.apply_schema_change(
                    SchemaChange(
                        state=state,
                        effective_schema=effective,
                        act=f"declarations update of template {template_name!r}",
                        template=template_name,
                        path=path,
                        migratable=False,
                    ),
                    write_row=write_row,
                    held_saves=held,
                    conn=conn,
                )
            return saved.held

    async def detach(
        self,
        state: str,
        template_name: str,
        *,
        migration: StateMigration | None = None,
        origin: WriteOrigin | None = None,
    ) -> StateDetached:
        """Remove an attachment and recompose the state's effective schema.

        With records stored, the loss of the template's fields narrows the schema: the guarded schema change
        (:meth:`apply_schema_change`) refuses it unless ``migration`` rewrites the records, which says what
        becomes of the template's data. The state's pending saves are applied first. Composed and written under
        the attachments lock, against the base schema and attachments no concurrent write can change meanwhile.
        Asks the state's EDIT, and nothing of any template. The migration runs in the view of whoever gives it.
        """
        self._ensure_available()
        async with self.attachments_lock():
            await self._asked_entry(state, OwnershipAct.EDIT)
            row = await self._require_attachment(state, template_name)
            await check_given_migration(state, migration)
            async with giver_view(migration):
                return await self._remove_attachment(SchemaChange, "detach", row, migration=migration, origin=origin)

    async def take_back_attachment(self, state: str, template_name: str) -> None:
        """Remove an attachment a save made and did not complete, leaving the state's records as they are.

        For the save that made it, under the attachments lock it still holds since. Admitted while no stored record
        holds a value at the attachment's path; one that does raises
        :class:`~tai42_contract.states.errors.SchemaNarrowsError` naming it, and the attachment stays. The records
        must fit the recomposed schema and the held saves are judged as by :meth:`detach`. Asks nothing.
        """
        self._ensure_available()
        async with self.attachments_lock():
            row = await self._require_attachment(state, template_name)
            await self._remove_attachment(AttachmentTakenBack, "take-back", row)

    async def _require_attachment(self, state: str, template_name: str) -> dict[str, Any]:
        """The stored attachment row; loud when the template is not attached on the state."""
        row = await self._store.get_attachment(state, template_name)
        if row is None:
            raise StateNotFoundError(f"template {template_name!r} is not attached on state {state!r}")
        return row

    async def _remove_attachment(
        self,
        kind: type[SchemaChange],
        act: str,
        row: Mapping[str, Any],
        *,
        migration: StateMigration | None = None,
        origin: WriteOrigin | None = None,
    ) -> StateDetached:
        """Remove the stored attachment ``row``, under the attachments lock, as the ``kind`` of change of its caller."""
        state, template_name = row["state"], row["template"]
        held = await drain_state(self, state, _deadline(), held="count", scan=act)
        decl = await self._require_declaration(state)
        remaining = [(m, p, pa) for m, p, pa, _d in await self._entry_attachments(decl) if m.name != template_name]
        effective = compose_effective_schema(await self._resolve_base_schema(decl), remaining)

        async def write_row(conn: AsyncConnection[Any]) -> None:
            await self._store.delete_attachment(state, template_name, conn=conn)

        saved = await self.apply_schema_change(
            kind(
                state=state,
                effective_schema=effective,
                act=f"{act} of template {template_name!r}",
                template=template_name,
                path=list(row["path"]),
            ),
            write_row=write_row,
            held_saves=held,
            migration=migration,
            origin=origin,
        )
        return StateDetached(version=saved.version, migrated=saved.migrated)

    async def effective_schema_for(self, state: str) -> dict[str, Any]:
        """The stored effective schema (base + every attachment's fragment) for a declared state.

        The schema every document validation reads.
        """
        self._ensure_available()
        return copy.deepcopy((await self._require_declaration(state)).effective_schema)

    async def served_declaration(self, name: str) -> dict[str, Any]:
        """The full served declaration read.

        ``schema`` (base), ``effective_schema``, ``subject_kinds``, ``default_subject_kind``,
        ``retention_days`` (``None`` for the deployment's default retention; with no default, records are
        kept forever), ``attachments[]``,
        ``regimes[]`` (the absolute regime paths every attachment declares) and ``updated_at`` (the
        ISO timestamp of the last write) — the one read a consumer's bind-time checks and the
        Studio's fields view consume. Carries the same fields the list read dumps, so an edit form
        round-trips a declaration (``retention_days`` included) without dropping any, and the ownership fields.
        Asks the state's READ.
        """
        self._ensure_available()
        entry = await self._asked_entry(name, OwnershipAct.READ)
        decl = served_row(entry)
        # Serialize ``updated_at`` through the same model dump the list read uses, so both
        # reads render the timestamp identically (pydantic's ISO ``…Z``), never two formats.
        updated_at = _row_to_declaration(decl).model_dump(mode="json")["updated_at"]
        return {
            "name": decl["name"],
            "description": decl.get("description") or "",
            "schema": decl["schema"],
            "effective_schema": decl["effective_schema"],
            "subject_kinds": list(decl["subject_kinds"]),
            "default_subject_kind": decl["default_subject_kind"],
            "retention_days": decl["retention_days"],
            "attachments": [
                {
                    "template": a.template,
                    "path": list(a.path),
                    "parameters": copy.deepcopy(a.parameters),
                    "declarations": copy.deepcopy(a.declarations),
                }
                for a in entry.attachments
            ],
            "regimes": [r.model_dump() for r in entry.served_regimes],
            "updated_at": updated_at,
            **shown_ownership(entry.ownership),
        }

    def regime_for_path(self, template: StateTemplate, relative_path: list[Any]) -> str:
        """The regime governing ``relative_path`` in ``template`` — for a consumer's bind-time single-writer check."""
        return regime_for(template, relative_path)

    async def _require_declaration(self, state: str) -> StateEntry:
        """The declaration's entry from the catalog snapshot; loud when undeclared."""
        entry = await self._catalog.catalog_entry(state)
        if entry is None:
            raise StateNotFoundError(f"no state declared as {state!r}")
        return entry

    async def _resolve_base_schema(self, entry: StateEntry) -> dict[str, Any]:
        """The base schema of an entry's declaration, a by-id one resolved with the right of the state's owner."""
        row = served_row(entry)
        return await _resolve_state_schema(f"state {row['name']!r} schema", row["schema"], entry.ownership.owner)

    async def _entry_attachments(
        self, entry: StateEntry, *, override: dict[str, StateTemplate] | None = None
    ) -> list[tuple[StateTemplate, list[str], dict[str, Any], dict[str, Any]]]:
        """The attachments an entry holds as ``(template, path, parameters, declarations)``, ordered by template name.

        Each has its validated template at the version the entry recorded; one whose template is gone is left out.
        ``override`` supplies a not-yet-stored template body (a template replace composes against the candidate).
        """
        override = override or {}
        out: list[tuple[StateTemplate, list[str], dict[str, Any], dict[str, Any]]] = []
        for a in entry.attachments:
            template = override.get(a.template)
            if template is None:
                if a.attached is None:
                    continue
                template = await self._template_at(a.template, a.attached)
            out.append((template, list(a.path), copy.deepcopy(a.parameters), copy.deepcopy(a.declarations)))
        return out

    async def _compose_effective(self, state: str, base_schema: dict[str, Any]) -> dict[str, Any]:
        """The effective schema for the resolved ``base_schema`` over the state's CURRENT attachments.

        An undeclared state has no attachments.
        """
        entry = await self._catalog.catalog_entry(state)
        attachments = [] if entry is None else await self._entry_attachments(entry)
        return compose_effective_schema(base_schema, [(m, p, pa) for m, p, pa, _d in attachments])

    async def _validate_attach_values(
        self, template: StateTemplate, parameters: dict[str, Any], declarations: dict[str, Any], owner: str
    ) -> None:
        """Validate an attach's parameter values and declarations by the kit's attach rules, loud on the first failure.

        The declarations ``check`` renders with the right of ``owner``, the template's, and runs in the view bound.
        """
        await validate_attach_values(
            template,
            parameters,
            declarations,
            partial(tai42_app.storage.resource_manager.render_held_text, holder=held_by(owner)),
        )
