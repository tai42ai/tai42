"""The attach lifecycle, subject validation, effective-schema composition, and attach-value validation.

Attaching or re-declaring a template validates its path/parameters/declarations, runs every
registered attach validator over the composed effective schema, and recomposes the state's
effective schema; subject validation refuses a subject a state's declaration does not admit.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from time import monotonic
from typing import Any

import jsonschema
from jsonschema import Draft202012Validator
from psycopg import AsyncConnection
from tai42_contract.app import tai42_app
from tai42_contract.states.errors import (
    AttachConflictError,
    StateNotFoundError,
    SubjectRefusedError,
    TemplateValidationError,
)
from tai42_contract.states.migration import StateMigration
from tai42_contract.states.models import (
    PERSON_KIND,
    AttachBody,
    StateDeclaration,
    StateSubject,
    StateTemplateDocument,
    WriteOrigin,
)
from tai42_contract.states.pending import HeldPendingSave, StateAttached, StateDetached
from tai42_contract.template import TemplateRenderError
from tai42_kit.utils.data.jq_errors import JqProgramError
from tai42_kit.utils.data.jq_util import run_jq_first
from tai42_kit.utils.data.json_schema_util import SCHEMA_REFS

from tai42_skeleton.states.db import states_settings
from tai42_skeleton.states.outbox.drain import drain_state
from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.catalog import StateEntry, served_row
from tai42_skeleton.states.service.migration import check_migration_program
from tai42_skeleton.states.service.rows import _resolve_state_schema, _row_to_declaration
from tai42_skeleton.states.service.schema_change import AttachmentTakenBack, SchemaChange
from tai42_skeleton.states.templates import StateTemplate, compose_effective_schema, regime_for

#: A template whose parameters and declarations an attach reads: validated, or its stored document.
type AttachedTemplate = StateTemplate | StateTemplateDocument


@dataclass(frozen=True)
class _AttachAdmission:
    """An admitted attach: what its write stores, and the template document its reconcilers see."""

    path: list[str]
    resolved: dict[str, Any]
    declarations: dict[str, Any]
    change: SchemaChange
    template_doc: StateTemplateDocument


def _deadline() -> float:
    return monotonic() + states_settings().outbox_drain_timeout_seconds


class _AttachmentMixin(_StatesServiceBase):
    async def _admit_subject(
        self, state: str, subject: StateSubject, *, admit_erasing: bool = False
    ) -> tuple[int, list[str], str]:
        """Refuse a subject ``state`` does not admit, from one narrow declaration read.

        Returns the declaration's ``(version, subject_kinds, default_subject_kind)``; an undeclared
        state raises :class:`StateNotFoundError`. ``admit_erasing`` as for
        :meth:`_validate_subject_admitted`.
        """
        scalars = await self._store.declaration_scalars(state)
        if scalars is None:
            raise StateNotFoundError(f"no state declared as {state!r}")
        await self._validate_subject_admitted(scalars[1], state, subject, admit_erasing=admit_erasing)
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

    async def list_attachments(self, state: str | None = None, *, template: str | None = None) -> list[dict[str, Any]]:
        self._ensure_available()
        if state is not None and template is not None:
            row = await self._store.get_attachment(state, template)
            rows = [] if row is None else [row]
        elif state is not None:
            entry = await self._catalog.catalog_entry(state)
            if entry is None:
                return []
            return [
                {
                    "state": state,
                    "template": a.template,
                    "path": list(a.path),
                    "parameters": copy.deepcopy(a.parameters),
                    "declarations": copy.deepcopy(a.declarations),
                }
                for a in entry.attachments
            ]
        elif template is not None:
            rows = await self._store.list_attachments_of_template(template)
        else:
            rows = await self._store.list_all_attachments()
        return [
            {
                "state": r["state"],
                "template": r["template"],
                "path": list(r["path"]),
                "parameters": dict(r["parameters"] or {}),
                "declarations": dict(r["declarations"] or {}),
            }
            for r in rows
        ]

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
        resolved parameters and the recomposed effective schema through the guarded schema change
        (:meth:`apply_schema_change`), which refuses a schema the stored records do not fit unless
        ``body.migration`` rewrites them (``origin`` completes each rewrite's ledger row). The
        reconcilers and the attach write share ONE transaction, so a reconciler's record writes
        commit with the attach or roll back together with a refusal, and are judged with the rest.
        ``body.options`` is a per-operation directive passed to the reconcilers, never stored.
        The state's pending
        saves are applied first; the validators and reconcilers read the committed records of the
        subjects held by a failed save or by a reply's outcome, and the held saves are returned. The admission and the
        write run under the attachments lock, so what the validators judge cannot change before
        the write.
        """
        self._ensure_available()
        options = dict(body.options or {})
        async with self.attachments_lock():
            decl = await self._require_declaration(state)
            if body.migration is not None:
                await check_migration_program(f"state {state!r}", body.migration)
            held = await drain_state(self, state, _deadline(), held="count", scan="attach")
            admitted = await self._admit_attach(state, template_name, body, decl)

            async def write_row(conn: AsyncConnection[Any]) -> None:
                await self._store.upsert_attachment(
                    state, template_name, admitted.path, admitted.resolved, admitted.declarations, conn=conn
                )

            async with self._store.begin() as conn:
                await self._run_attach_reconcilers(
                    self._attach_reconcilers.all(),
                    state,
                    admitted.template_doc,
                    "attach",
                    previous_declarations=None,
                    new_declarations=admitted.declarations,
                    options=options,
                    conn=conn,
                )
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

        The same path, conflict, value, schema, migration-program and attach-validator refusals, raised
        the same way, and the refusal of a schema that narrows the stored one while records exist.
        Takes no lock and applies no pending save, so whether each record fits is judged by the attach.
        """
        self._ensure_available()
        decl = await self._require_declaration(state)
        if body.migration is not None:
            await check_migration_program(f"state {state!r}", body.migration)
        admitted = await self._admit_attach(state, template_name, body, decl)
        if body.migration is None and await self._store.count_records(state):
            admitted.change.refuse_lost_fields(decl["effective_schema"])

    async def _admit_attach(
        self, state: str, template_name: str, body: AttachBody, decl: dict[str, Any]
    ) -> _AttachAdmission:
        """Every refusal of attaching ``template_name`` on ``state``, and what its write stores."""
        path = list(body.path)
        parameters = dict(body.parameters or {})
        declarations = dict(body.declarations or {})
        template = await self._get_template_or_raise(template_name)
        self._validate_attach_path(path)
        if await self._store.get_attachment(state, template_name) is not None:
            raise AttachConflictError(
                f"template {template_name!r} is already attached on state {state!r} — detach it to change "
                f"path/parameters"
            )
        await self._validate_attach_values(template, parameters, declarations)
        resolved = self._effective_parameters(template, parameters)
        existing = await self._load_state_attachments(state)
        effective = compose_effective_schema(
            await _resolve_state_schema(f"state {state!r} schema", decl["schema"]),
            [*[(m, p, pa) for m, p, pa, _d in existing], (template, list(path), resolved)],
        )
        template_doc = StateTemplateDocument.model_validate(template.to_document())
        await self._run_attach_validators(state, path, template_doc, declarations, effective)
        change = SchemaChange(
            state=state,
            effective_schema=effective,
            act=f"attach of template {template_name!r}",
            template=template_name,
            path=path,
        )
        return _AttachAdmission(path, resolved, declarations, change, template_doc)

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
        and the write share ONE transaction. ``options`` is a per-operation directive
        passed to the reconcilers, never stored. The state's pending saves are applied first;
        the saves held by a failed save or by a reply's outcome are returned. Runs under the attachments lock.
        """
        self._ensure_available()
        declarations = dict(declarations or {})
        options = dict(options or {})
        async with self.attachments_lock():
            row = await self._store.get_attachment(state, template_name)
            if row is None:
                raise StateNotFoundError(f"template {template_name!r} is not attached on state {state!r}")
            held = await drain_state(self, state, _deadline(), held="count", scan="update_attachment_declarations")
            template = await self._get_template_or_raise(template_name)
            await self._validate_attach_values(template, dict(row["parameters"] or {}), declarations)
            effective = await self._compose_effective(state, (await self._require_declaration(state))["schema"])
            template_doc = StateTemplateDocument.model_validate(template.to_document())
            path = list(row["path"])
            await self._run_attach_validators(state, path, template_doc, declarations, effective)

            async def write_row(conn: AsyncConnection[Any]) -> None:
                await self._store.update_attachment_declarations(state, template_name, declarations, conn=conn)

            async with self._store.begin() as conn:
                await self._run_attach_reconcilers(
                    self._attach_reconcilers.all(),
                    state,
                    template_doc,
                    "update_declarations",
                    previous_declarations=dict(row["declarations"] or {}),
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
        """
        return await self._remove_attachment(
            SchemaChange, "detach", state, template_name, migration=migration, origin=origin
        )

    async def take_back_attachment(self, state: str, template_name: str) -> None:
        """Remove an attachment a save made and did not complete, leaving the state's records as they are.

        For the save that made it, under the attachments lock it still holds since. Admitted while no stored record
        holds a value at the attachment's path; one that does raises
        :class:`~tai42_contract.states.errors.SchemaNarrowsError` naming it, and the attachment stays. The records
        must fit the recomposed schema and the held saves are judged as by :meth:`detach`.
        """
        await self._remove_attachment(AttachmentTakenBack, "take-back", state, template_name)

    async def _remove_attachment(
        self,
        kind: type[SchemaChange],
        act: str,
        state: str,
        template_name: str,
        *,
        migration: StateMigration | None = None,
        origin: WriteOrigin | None = None,
    ) -> StateDetached:
        """Remove an attachment through the guarded schema change, as the ``kind`` of change its caller makes."""
        self._ensure_available()
        async with self.attachments_lock():
            row = await self._store.get_attachment(state, template_name)
            if row is None:
                raise StateNotFoundError(f"template {template_name!r} is not attached on state {state!r}")
            if migration is not None:
                await check_migration_program(f"state {state!r}", migration)
            held = await drain_state(self, state, _deadline(), held="count", scan=act)
            decl = await self._require_declaration(state)
            remaining = [
                (m, p, pa) for m, p, pa, _d in await self._load_state_attachments(state) if m.name != template_name
            ]
            effective = compose_effective_schema(
                await _resolve_state_schema(f"state {state!r} schema", decl["schema"]), remaining
            )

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
        return (await self._require_declaration(state))["effective_schema"]

    async def served_declaration(self, name: str) -> dict[str, Any]:
        """The full served declaration read.

        ``schema`` (base), ``effective_schema``, ``subject_kinds``, ``default_subject_kind``,
        ``retention_days`` (``None`` when the state keeps records forever), ``attachments[]``,
        ``regimes[]`` (the absolute regime paths every attachment declares) and ``updated_at`` (the
        ISO timestamp of the last write) — the one read a consumer's bind-time checks and the
        Studio's fields view consume. Carries the same fields the list read dumps, so an edit form
        round-trips a declaration (``retention_days`` included) without dropping any.
        """
        self._ensure_available()
        entry = await self._catalog.catalog_entry(name)
        if entry is None:
            raise StateNotFoundError(f"no state declared as {name!r}")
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
        }

    def regime_for_path(self, template: StateTemplate, relative_path: list[Any]) -> str:
        """The regime governing ``relative_path`` in ``template`` — for a consumer's bind-time single-writer check."""
        return regime_for(template, relative_path)

    async def _require_declaration(self, state: str) -> dict[str, Any]:
        """A deep copy of the declaration row from the catalog snapshot; loud when undeclared."""
        entry = await self._catalog.catalog_entry(state)
        if entry is None:
            raise StateNotFoundError(f"no state declared as {state!r}")
        return served_row(entry)

    async def _require_declaration_decl(self, state: str) -> StateDeclaration:
        return _row_to_declaration(await self._require_declaration(state))

    async def _load_state_attachments(
        self, state: str, *, override: dict[str, StateTemplate] | None = None
    ) -> list[tuple[StateTemplate, list[str], dict[str, Any], dict[str, Any]]]:
        """Every attachment on the state as ``(template, path, parameters, declarations)``, ordered by template name.

        Served from the catalog snapshot at the declaration's current version. ``override``
        supplies a not-yet-stored template body (a template replace composes against the
        candidate). An undeclared state has no attachments.
        """
        entry = await self._catalog.catalog_entry(state)
        if entry is None:
            return []
        return await self._entry_attachments(entry, override=override)

    async def _entry_attachments(
        self, entry: StateEntry, *, override: dict[str, StateTemplate] | None = None
    ) -> list[tuple[StateTemplate, list[str], dict[str, Any], dict[str, Any]]]:
        """The attachments an entry holds, each with its validated template at the version the entry recorded."""
        override = override or {}
        out: list[tuple[StateTemplate, list[str], dict[str, Any], dict[str, Any]]] = []
        for a in entry.attachments:
            template = override.get(a.template) or await self._template_at(a.template, a.template_version, a.body)
            out.append((template, list(a.path), copy.deepcopy(a.parameters), copy.deepcopy(a.declarations)))
        return out

    async def _compose_effective(self, state: str, base_schema: Any) -> dict[str, Any]:
        """The effective schema for ``base_schema`` over the state's CURRENT attachments.

        ``base_schema`` is the ``TemplatedText | dict`` union (a by-id base resolves to its
        schema); composition is over the resolved schema.
        """
        resolved_base = await _resolve_state_schema(f"state {state!r} schema", base_schema)
        attachments = await self._load_state_attachments(state)
        return compose_effective_schema(resolved_base, [(m, p, pa) for m, p, pa, _d in attachments])

    def _validate_attach_path(self, path: Any) -> None:
        if not isinstance(path, list):
            raise AttachConflictError("attach path must be a list of object keys")
        for seg in path:
            if not isinstance(seg, str) or not seg:
                raise AttachConflictError(
                    f"attach path segment {seg!r} must be a non-empty object key (an attach never sits on a list index)"
                )

    @staticmethod
    def _effective_parameters(template: StateTemplate, parameters: dict[str, Any]) -> dict[str, Any]:
        """The parameter map an attach PERSISTS: the template's defaults overlaid by the client's supplied values."""
        return attach_parameters(template, parameters)

    async def _validate_attach_values(
        self, template: StateTemplate, parameters: dict[str, Any], declarations: dict[str, Any]
    ) -> None:
        """Validate an attach's effective parameter values and declarations (:func:`validate_attach_values`)."""
        await validate_attach_values(template, parameters, declarations)


def attach_parameters(template: AttachedTemplate, parameters: dict[str, Any]) -> dict[str, Any]:
    """The parameter map an attach persists: the template's defaults overlaid by the supplied values."""
    defaults = {name: copy.deepcopy(p.default) for name, p in template.parameters.items() if p.has_default}
    return {**defaults, **dict(parameters or {})}


async def validate_attach_values(
    template: AttachedTemplate, parameters: dict[str, Any], declarations: dict[str, Any]
) -> None:
    """Validate an attach's effective parameter values and declarations, loud on the first failure.

    Reads the template's parameters and declarations alone, so a validated template and its stored
    document answer alike: :func:`validate_attach_parameters`, :func:`validate_attach_declarations_schema`,
    then :func:`evaluate_declarations_check`.
    """
    effective = validate_attach_parameters(template, parameters)
    validate_attach_declarations_schema(template, declarations)
    await evaluate_declarations_check(template, declarations, effective)


def validate_attach_parameters(template: AttachedTemplate, parameters: dict[str, Any]) -> dict[str, Any]:
    """The attach's effective parameters, each against its parameter schema; answers the effective map."""
    effective = attach_parameters(template, parameters)
    _validate_effective_parameters(template, effective)
    return effective


def _validate_effective_parameters(template: AttachedTemplate, effective: dict[str, Any]) -> None:
    """Each effective parameter value against its parameter schema, and every no-default parameter supplied.

    Loud on the first failure.
    """
    for name, value in effective.items():
        param = template.parameters.get(name)
        if param is None:
            raise TemplateValidationError(f"attach supplies unknown parameter {name!r} for template {template.name!r}")
        try:
            Draft202012Validator(param.schema_, registry=SCHEMA_REFS).validate(value)
        except jsonschema.ValidationError as exc:
            raise TemplateValidationError(f"attach parameter {name!r} is invalid: {exc.message}") from exc
    for name, param in template.parameters.items():
        if not param.has_default and name not in effective:
            raise TemplateValidationError(
                f"attach of template {template.name!r} must supply parameter {name!r} (it has no default)"
            )


def validate_attach_declarations_schema(template: AttachedTemplate, declarations: dict[str, Any]) -> None:
    """The attach's declarations against the template's declarations schema; none where it declares none."""
    if template.declarations is None:
        if declarations:
            raise TemplateValidationError(
                f"template {template.name!r} declares no declarations section, so none may be supplied"
            )
        return
    try:
        Draft202012Validator(template.declarations.schema_, registry=SCHEMA_REFS).validate(declarations)
    except jsonschema.ValidationError as exc:
        raise TemplateValidationError(
            f"attach declarations are invalid under template {template.name!r}: {exc.message}"
        ) from exc


async def evaluate_declarations_check(
    template: AttachedTemplate, declarations: dict[str, Any], effective: dict[str, Any]
) -> None:
    """Run the template's optional declarations ``check`` over ``declarations``, ``$parameters`` bound to ``effective``.

    The check renders as the acting principal, then evaluates; a failure or a non-``true`` result refuses.
    """
    if template.declarations is None or template.declarations.check is None:
        return
    try:
        # The program's failure is the check's refusal; a pool fault is not and propagates.
        rendered = await tai42_app.storage.resource_manager.render_templated_text(template.declarations.check)
        result = await run_jq_first(rendered, declarations, variables={"parameters": effective})
    except (JqProgramError, TemplateRenderError) as exc:
        raise TemplateValidationError(
            f"template {template.name!r} declarations check failed to evaluate: {exc}"
        ) from exc
    if result is not True:
        message = result if isinstance(result, str) else "the declarations violate the template's check rule"
        raise TemplateValidationError(f"attach declarations rejected by template {template.name!r}: {message}")
