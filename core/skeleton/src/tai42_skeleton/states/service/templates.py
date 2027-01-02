"""The template lifecycle, the version-keyed template entries and the rendered-template facet reads.

Stores and serves template documents. A template is validated once per stored ``version`` (an inline fragment's
validated template is held in the catalog snapshot; a by-id fragment is resolved through the resource manager on
use, so it follows the stored resource). A save renders and compiles every ``check`` / ``template_jq`` /
``reconcile`` body — the point a stored resource can be fetched — keeps the rendered ``template_jq`` texts beside
the document, which are the ones run, re-validates every live attach, and writes the template with every attached
declaration's version bump in one transaction. The rendered template (every body as jq text, the input programs
ordered) is served from the rendered-template cache.
"""

from __future__ import annotations

import copy
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.ownership import OwnershipAct, RecordOutOfReachError, UpsertDecision
from tai42_contract.states.errors import (
    SchemaValidationError,
    StateNotFoundError,
    TemplateExistsError,
    TemplateInUseError,
    TemplateValidationError,
)
from tai42_contract.states.migration import StateMigration
from tai42_contract.states.models import StateTemplateDocument, WriteOrigin
from tai42_contract.states.ownership import STATE_TEMPLATE_KIND, StateTemplateOwnership
from tai42_contract.states.pending import HeldPendingSave, StateTemplateSaved
from tai42_contract.states.rendered import (
    RenderedAttachment,
    RenderedStateTemplate,
    RenderedTemplateDeclarations,
    RenderedTemplateJq,
)
from tai42_contract.template import TemplatedText, TemplateRenderError
from tai42_kit.compute import compute_pool
from tai42_kit.states.schema_change_rules import SchemaChange
from tai42_kit.states.template_jq import input_order, sibling_prelude
from tai42_kit.states.template_refs import state_template_template_refs
from tai42_kit.states.templates import (
    StateTemplate,
    compile_programs,
    compose_effective_schema,
    effective_parameters,
    validate_template,
)
from tai42_kit.utils.data.jq_library_provider import bound_view
from tai42_kit.utils.data.jq_settings import jq_settings
from tai42_kit.utils.render import resolve_schema_body

from tai42_skeleton.ownership.check import act_refusals, check_act, records_in_reach
from tai42_skeleton.ownership.owner_write import owners_upsert, owners_write
from tai42_skeleton.ownership.standing import creating_owner
from tai42_skeleton.states.db import states_settings
from tai42_skeleton.states.outbox.drain import drain_state
from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.catalog import StoredTemplate, TemplateEntry
from tai42_skeleton.states.service.functions import AttachedPrograms, SharedFunctionError, input_programs
from tai42_skeleton.states.service.migration import ProgramBinding, check_migration_program
from tai42_skeleton.states.service.rendered import RenderedEntry, rendered_digest
from tai42_skeleton.states.service.rows import _SCHEMA_BODY_ADAPTER, shown_ownership
from tai42_skeleton.states.service.template_states import OthersRefusals, attached_refusal, own_states
from tai42_skeleton.storage.references import assert_templates_usable
from tai42_skeleton.template.settings import template_cache_settings
from tai42_skeleton.template.stored_uses import held_by

#: The ``version`` a rendered candidate (a document not stored) carries.
CANDIDATE_VERSION = "candidate"


@dataclass(frozen=True, slots=True)
class _AttachmentRewrite:
    """One live attach under a template's new body: its effective parameters, the schema its state then has."""

    state: str
    template: str
    path: list[str]
    parameters: dict[str, Any]
    declarations: dict[str, Any]
    effective_schema: dict[str, Any]

    @property
    def change(self) -> SchemaChange:
        """The change of the state's effective schema the replace makes."""
        return SchemaChange(
            state=self.state,
            effective_schema=self.effective_schema,
            act=f"replace of template {self.template!r}",
            template=self.template,
            path=self.path,
        )


@dataclass(frozen=True, slots=True)
class TemplateWrite:
    """A validated template document as it is stored: its ``body`` and each program's rendered text, by name."""

    template: StateTemplate
    body: dict[str, Any]
    programs: dict[str, str]


@dataclass(frozen=True, slots=True)
class OwnedTemplate:
    """A stored template as its read door answers from it: whose it is, and ``jq_source``, its jq file as typed."""

    document: StateTemplateDocument
    ownership: StateTemplateOwnership
    jq_source: str | None


def stored_template(row: Mapping[str, Any]) -> StoredTemplate:
    """The template a stored ``row`` holds."""
    return StoredTemplate(
        version=int(row["version"]), body=row["body"], programs=row["programs"], ownership=row["ownership"]
    )


class _TemplateMixin(_StatesServiceBase):
    async def _resolve_template_body(self, name: str, body: dict[str, Any], owner: str) -> tuple[dict[str, Any], bool]:
        """Resolve a stored template body's fragment ``schema`` to the plain fragment dict callers work on.

        The ``TemplatedText | dict`` union becomes the plain fragment dict
        :func:`validate_template` and every composition work on, returning
        ``(body_with_resolved_schema, was_by_id)``.

        An inline dict fragment is used as-is (``was_by_id`` False). A by-id (or inline
        templated) fragment is rendered with the right of ``owner``, the template's, and parsed to its
        schema (``was_by_id`` True); an unfetchable id, or a body that does not render to a JSON object,
        raises loudly naming the template. The stored body keeps the union — only this in-memory copy
        carries the resolved fragment.
        """
        typed = _SCHEMA_BODY_ADAPTER.validate_python(body.get("schema", {}))
        if not isinstance(typed, TemplatedText):
            return body, False
        fragment = await resolve_schema_body(f"template {name!r} schema", typed, holder=held_by(owner))
        return {**body, "schema": fragment}, True

    async def _template_at(self, name: str, stored: StoredTemplate) -> StateTemplate:
        """The validated template ``name`` as ``stored``.

        An inline-fragment template is validated once per version and held in the catalog
        snapshot; a by-id fragment is resolved and validated on every call, so it always tracks
        the stored resource it names. A body that does not validate raises loudly.
        """
        template, _entry = await self._validated_entry(name, stored)
        return template

    async def _validated_entry(self, name: str, stored: StoredTemplate) -> tuple[StateTemplate, TemplateEntry]:
        """The validated template ``name`` as ``stored`` and the entry built for its version.

        The entry returned is the one for that version even when a concurrent reader has since
        inserted a higher version, so the caller serves exactly the version it read.
        """
        cached = self._catalog.template_at(name, stored.version)
        if cached is not None and cached.template is not None:
            return cached.template, cached
        resolved_body, by_id = await self._resolve_template_body(name, stored.body, stored.ownership.owner)
        template = validate_template(resolved_body)
        entry = self._catalog.insert_template(name, TemplateEntry(stored=stored, template=None if by_id else template))
        return template, entry

    async def _stored_template(self, name: str) -> StoredTemplate | None:
        """The template ``name`` as stored now (one ``SELECT version`` probe), or ``None`` when absent.

        On a miss the row is read and served at the version that read returned, even when a
        concurrent reader in this process has since inserted a newer one.
        """
        version = await self._store.template_version(name)
        if version is None:
            self._catalog.drop_template(name)
            return None
        cached = self._catalog.template_at(name, version)
        if cached is not None:
            return cached.stored
        row = await self._store.get_template(name)
        if row is None:
            self._catalog.drop_template(name)
            return None
        _template, entry = await self._validated_entry(name, stored_template(row))
        return entry.stored

    async def list_templates(self) -> list[StateTemplateDocument]:
        """Every stored template, whoever asks.

        A stored body the model refuses is a fault: the parse's ``ValidationError`` propagates.
        """
        self._ensure_available()
        return [StateTemplateDocument.model_validate(row["body"]) for row in await self._store.list_templates()]

    async def _template_rows_in_reach(self) -> list[dict[str, Any]]:
        rows = await self._store.list_templates()
        return [row for row, _ownership in await records_in_reach((row, row["ownership"]) for row in rows)]

    async def templates_in_reach(self) -> list[StateTemplateDocument]:
        """The stored templates the acting principal reads."""
        self._ensure_available()
        return [StateTemplateDocument.model_validate(row["body"]) for row in await self._template_rows_in_reach()]

    async def list_templates_catalog(self) -> list[dict[str, Any]]:
        """The template-catalog projection the ``GET /api/state-templates`` list serves.

        Each stored document in the acting principal's reach plus ``attached_to_own`` and ``attached_to_others`` (the
        number of states of the principal's and of others the template is attached on), ``delete_refusal`` (why the
        principal's delete of it is refused: it is not theirs, or it is attached; else ``None``), ``shipped_default``
        (true when the template carries a seed ``shipped_hash`` — an unedited shipped default), and its ownership
        fields. The attached states are one query over every template, and which are the principal's one more. A
        stored body the model refuses is a fault: the parse's ``ValidationError`` propagates.
        """
        self._ensure_available()
        attached = await self._store.attached_template_states()
        rows = await self._template_rows_in_reach()
        own = await own_states(self._store, {state for row in rows for state in attached.get(row["id"], ())})
        not_theirs = await act_refusals(((row["name"], row["ownership"]) for row in rows), OwnershipAct.DELETE)
        catalog: list[dict[str, Any]] = []
        for row in rows:
            document = StateTemplateDocument.model_validate(row["body"]).model_dump()
            states = attached.get(row["id"], [])
            yours = own.intersection(states)
            document["attached_to_own"] = len(yours)
            document["attached_to_others"] = len(states) - len(yours)
            refusal = not_theirs[row["name"]]
            if refusal is None and states:
                refusal = attached_refusal(row["name"], states, yours)
            document["delete_refusal"] = None if refusal is None else str(refusal)
            document["shipped_default"] = row["shipped_hash"] is not None
            catalog.append({**document, **shown_ownership(row["ownership"])})
        return catalog

    async def get_template(self, name: str) -> StateTemplateDocument:
        """The stored template ``name``, once its READ is asked."""
        self._ensure_available()
        stored = await self._stored_template(name)
        if stored is None:
            raise RecordOutOfReachError(STATE_TEMPLATE_KIND, name)
        return await self._read_document(name, stored)

    async def _read_document(self, name: str, stored: StoredTemplate) -> StateTemplateDocument:
        await check_act(stored.ownership, OwnershipAct.READ, name=name)
        await self._template_at(name, stored)  # loud on a corrupt stored body
        return StateTemplateDocument.model_validate(stored.body)

    async def owned_template(self, name: str) -> OwnedTemplate:
        """The stored template ``name`` as its row holds it, once its READ is asked."""
        self._ensure_available()
        row = await self._template_row(name)
        document = await self._read_document(name, stored_template(row))
        return OwnedTemplate(document=document, ownership=row["ownership"], jq_source=row["jq_source"])

    async def ownership_of_template(self, name: str) -> StateTemplateOwnership:
        """The ownership of the template ``name``, whoever asks; an absent one is refused as one out of reach."""
        self._ensure_available()
        return (await self._template_row(name))["ownership"]

    async def _template_row(self, name: str) -> dict[str, Any]:
        row = await self._store.get_template(name)
        if row is None:
            raise RecordOutOfReachError(STATE_TEMPLATE_KIND, name)
        return row

    def template_write_held(self, name: str) -> AbstractAsyncContextManager[UpsertDecision[StateTemplateOwnership]]:
        """Hold the template ``name`` for the block, a write of it by its owner; outer to every other lock of the write.

        An existing one is asked its EDIT.
        """
        self._ensure_available()

        async def read() -> StateTemplateOwnership | None:
            row = await self._store.get_template(name)
            return None if row is None else row["ownership"]

        return owners_upsert(STATE_TEMPLATE_KIND, name, read=read)

    def template_delete_held(self, name: str) -> AbstractAsyncContextManager[StateTemplateOwnership]:
        """Hold the template ``name`` for the block, its owner's delete; outer to every other lock of the delete."""
        self._ensure_available()
        return owners_write(
            STATE_TEMPLATE_KIND, name, OwnershipAct.DELETE, read=lambda: self.ownership_of_template(name)
        )

    async def _validated_template_write(self, doc: StateTemplateDocument, owner: str) -> TemplateWrite:
        """Validate a template document for storing.

        The fragment ``schema`` is the ``TemplatedText | dict`` union: a by-id fragment is resolved
        for structural validation and every ``check`` / ``template_jq`` / ``reconcile`` body, by id
        or inline, is rendered and compiled here, the point a stored resource can be fetched (an id that cannot
        be fetched or rendered fails loudly, naming the template), with the right of ``owner``, the template's.
        A ``template_jq`` program's text rendered here is the one stored and run; every body compiles in the view
        the caller has bound. The stored body is the canonical
        document carrying the ORIGINAL union fragment, so a read serves a by-id reference back unchanged.
        Every id the document names that the store lacks raises :class:`TemplateValidationError` first.
        """
        await assert_templates_usable(state_template_template_refs(doc), TemplateValidationError)
        body = doc.model_dump(by_alias=True)
        resolved_body, _by_id = await self._resolve_template_body(doc.name, body, owner)
        template = validate_template(resolved_body)
        rendered: dict[int, str] = {}

        async def render(text: TemplatedText) -> str:
            rendered[id(text)] = await tai42_app.storage.resource_manager.render_held_text(text, held_by(owner))
            return rendered[id(text)]

        await compile_programs(template, render)
        return TemplateWrite(
            template,
            {**template.to_document(), "schema": body["schema"]},
            {name: rendered[id(program.jq)] for name, program in template.template_jq.items()},
        )

    async def put_template(
        self,
        doc: StateTemplateDocument,
        *,
        replace: bool,
        jq_source: str | None = None,
        before_write: Callable[[], Awaitable[object]] | None = None,
        migration: StateMigration | None = None,
        origin: WriteOrigin | None = None,
    ) -> StateTemplateSaved:
        """Store a template document with its jq file's text as typed, ``jq_source``, every live attach validated first.

        A live attach is one made to the record the write replaces: a create has none, and an attachment made to an
        earlier record under the name keeps its schema and its records, its state's version stamped alone.
        Under the attachments lock, so what the validators judge cannot change before the write, every registered
        attach validator runs over each live attach, the state's effective schema composed with the new body (a raise
        leaves the stored document untouched); overwriting an existing name without ``replace`` raises
        :class:`TemplateExistsError`. Every attached state's pending saves are applied, then one transaction writes
        the document and changes each attached state's schema, which refuses for the records it does not fit
        (:meth:`apply_schema_change`). A state of the template owner's is named by its refusal; those of others that
        refuse are a count. ``before_write`` runs inside that transaction, after every check has passed: a raise
        from it leaves the document as it was.

        ``migration`` rewrites the records of every state the template is attached to: its program reads the
        attached subtree as the template's other programs do (``$parameters``, ``$declarations`` and the new
        document's sibling defs bound) and returns the new one, and each rewrite's ledger row is completed from
        ``origin``. A program that does not compile raises
        :class:`~tai42_contract.states.errors.MigrationProgramError`, attached or not.

        Every program of the write, the template's and the migration's, composes in the view the caller has bound.
        """
        self._ensure_available()
        name = doc.name
        existing = await self._store.get_template(name)
        ownership = (
            StateTemplateOwnership(owner=creating_owner(STATE_TEMPLATE_KIND))
            if existing is None
            else existing["ownership"]
        )
        write = await self._validated_template_write(doc, ownership.owner)
        written = StateTemplateDocument.model_validate(write.body)
        prelude = ""
        if migration is not None:
            rendered = await self._render_entry(write.template, write.programs, ownership.owner, None)
            prelude = rendered.sibling_prelude
            await check_migration_program(
                f"template {name!r}", migration, ProgramBinding(parameters={}, declarations={}, prelude=prelude)
            )
        migrated = 0
        async with self.attachments_lock():
            await self.refuse_existing_template(name, replace=replace)
            others = OthersRefusals(name)
            live = [] if existing is None else await self._store.list_attachments_to_record(existing["id"])
            rewrites = await self._attachment_rewrites(write.template, written, ownership.owner, live, others)
            naming = await self._store.list_attachments_of_template(name)
            await self._refuse_functions_of(write, naming, ownership.owner, others)
            states = [item.state for item in rewrites]
            reading = [row["state"] for row in naming]
            deadline = time.monotonic() + states_settings().outbox_drain_timeout_seconds
            held: dict[str, list[HeldPendingSave]] = {}
            for state in states:
                with others.judging(state):
                    held[state] = await drain_state(self, state, deadline, held="count", scan="template replace")
            others.refuse()
            # One transaction: every attached declaration is locked (sorted order) before the template
            # row changes, and each schema change bumps its declaration's version, so no reader
            # sees the new template with the old version of a declaration that names it.
            async with self._store.begin() as conn:
                await self._store.lock_declarations(reading, conn=conn)
                version = await self._store.upsert_template(
                    name,
                    write.body,
                    None,
                    programs=write.programs,
                    jq_source=jq_source,
                    ownership=ownership,
                    conn=conn,
                )
                if len(reading) > len(states):
                    await self._store.restamp_attached([name], conn=conn)
                for item in rewrites:
                    with others.judging(item.state):
                        saved = await self.apply_schema_change(
                            item.change,
                            held_saves=held[item.state],
                            migration=migration,
                            binding=ProgramBinding(
                                path=tuple(item.path),
                                parameters=item.parameters,
                                declarations=item.declarations,
                                prelude=prelude,
                            ),
                            origin=origin,
                            conn=conn,
                        )
                        migrated += saved.migrated or 0
                others.refuse()
                if before_write is not None:
                    await before_write()
        return StateTemplateSaved(template=written, version=version, migrated=None if migration is None else migrated)

    async def _refuse_functions_of(
        self, write: TemplateWrite, naming: list[dict[str, Any]], owner: str, others: OthersRefusals
    ) -> None:
        """Refuse the write when a program of it makes a jq function another attachment makes.

        ``naming`` are the attachments that name the template, whichever record each was made to: the library holds
        the functions the new programs make on every one, and does not build with two alike.
        Both are named where every state that shares a function is the caller's; else the refusal is the count of
        ``others``.
        """
        programs = input_programs(write.body.get("template_jq"), write.programs)
        attached = [
            AttachedPrograms(
                state=row["state"],
                template=row["template"],
                path=tuple(row["path"]),
                parameters=effective_parameters(write.template, dict(row["parameters"] or {})),
                declarations=dict(row["declarations"] or {}),
                programs=programs,
                owner=owner,
            )
            for row in sorted(naming, key=lambda one: one["state"])
        ]
        try:
            await self._refuse_shared_functions(attached, replaced=write.template.name)
        except SharedFunctionError as exc:
            for state in sorted(exc.states - await own_states(self._store, exc.states)):
                others.count(state)
            raise (others.refusal() or TemplateValidationError(str(exc))) from None

    async def _attachment_rewrites(
        self,
        template: StateTemplate,
        template_doc: StateTemplateDocument,
        owner: str,
        rows: list[dict[str, Any]],
        others: OthersRefusals,
    ) -> list[_AttachmentRewrite]:
        """What a write of ``owner``'s ``template`` at its new body makes of its live attaches ``rows``, in state order.

        An attach that no longer validates raises :class:`TemplateInUseError` naming it, or is counted in ``others``.
        """
        others.own = await own_states(self._store, [row["state"] for row in rows])
        rewrites: list[_AttachmentRewrite] = []
        for row in sorted(rows, key=lambda one: one["state"]):
            with others.judging(row["state"]):
                rewrites.append(await self._attachment_rewrite(template, template_doc, owner, row))
        others.refuse()
        return rewrites

    async def _attachment_rewrite(
        self, template: StateTemplate, template_doc: StateTemplateDocument, owner: str, row: Mapping[str, Any]
    ) -> _AttachmentRewrite:
        state, path = row["state"], list(row["path"])
        parameters, declarations = dict(row["parameters"] or {}), dict(row["declarations"] or {})
        entry = await self._require_declaration(state)
        try:
            await self._validate_attach_values(template, parameters, declarations, owner)
            effective = compose_effective_schema(
                await self._resolve_base_schema(entry),
                [
                    (m, p, pa)
                    for m, p, pa, _d in await self._entry_attachments(entry, override={template.name: template})
                ],
            )
            await self._run_attach_validators(state, path, template_doc, declarations, effective)
        except (TemplateValidationError, SchemaValidationError) as exc:
            raise TemplateInUseError(
                f"template {template.name!r} cannot be replaced: its attach on state {state!r} "
                f"no longer validates: {exc}"
            ) from exc
        return _AttachmentRewrite(
            state=state,
            template=template.name,
            path=path,
            parameters=effective_parameters(template, parameters),
            declarations=declarations,
            effective_schema=effective,
        )

    async def refuse_existing_template(self, name: str, *, replace: bool) -> None:
        """Raise :class:`TemplateExistsError` when a template ``name`` is stored and ``replace`` is not set."""
        self._ensure_available()
        if not replace and await self._store.get_template(name) is not None:
            raise TemplateExistsError(f"template {name!r} already exists — upload with replace=true to overwrite it")

    async def delete_template(self, name: str, *, before_delete: Callable[[], Awaitable[object]] | None = None) -> None:
        """Delete a template document; refused while it is attached, another's state counted and never named.

        An attachment made to an earlier record under the name does not hold it; its state's version is stamped.

        Runs under the attachments lock, so no attach or template write lands between the checks and the
        delete. ``before_delete`` runs under the same lock once the document is found and not attached, before
        it is deleted; a raise from it leaves the document stored.
        """
        self._ensure_available()
        async with self.attachments_lock():
            row = await self._template_row(name)
            attachments = await self._store.list_attachments_to_record(row["id"])
            if attachments:
                states = [attachment["state"] for attachment in attachments]
                raise attached_refusal(name, states, await own_states(self._store, states))
            if before_delete is not None:
                await before_delete()
            await self._store.remove_templates([name])

    # -- rendered templates ----------------------------------------------------
    async def _render_body(self, template: StateTemplate, where: str, text: TemplatedText, owner: str) -> str:
        try:
            return await tai42_app.storage.resource_manager.render_held_text(text, held_by(owner))
        except TemplateRenderError as exc:
            raise TemplateValidationError(f"template {template.name!r} {where} {exc}") from exc

    async def _render_entry(
        self, template: StateTemplate, programs: Mapping[str, str], owner: str, version_prefix: str | None
    ) -> RenderedEntry:
        """Render the declarations check of ``template`` with the right of its ``owner`` and order its input programs.

        ``programs`` is the rendered text of each of its programs, by name.
        A stored template's served ``version`` is ``"<version_prefix>:<digest>"``, the digest taken
        over everything this render produced; a candidate (``version_prefix`` ``None``) carries
        :data:`CANDIDATE_VERSION`.
        """
        bodies = {name: programs[name] for name in template.template_jq}
        inputs = {name: bodies[name] for name, program in template.template_jq.items() if program.purpose == "input"}
        order = await compute_pool().run(input_order, inputs, timeout=jq_settings().timeout_seconds)
        check: str | None = None
        if template.declarations is not None and template.declarations.check is not None:
            check = await self._render_body(template, "declarations check", template.declarations.check, owner)
        served = RenderedStateTemplate(
            name=template.name,
            description=template.description,
            version=CANDIDATE_VERSION,
            parameters=dict(template.parameters),
            schema=template.schema,
            regimes=list(template.regimes),
            reads=template.reads,
            declarations=(
                None
                if template.declarations is None
                else RenderedTemplateDeclarations(schema=template.declarations.schema_, check=check)
            ),
            trace=template.trace,
            template_jq={
                name: RenderedTemplateJq(
                    purpose=program.purpose,
                    jq=bodies[name],
                    params=list(program.params),
                    reads=[list(p) for p in program.reads],
                    writes=[list(p) for p in program.writes],
                )
                for name, program in template.template_jq.items()
            },
            input_order=order,
        )
        if version_prefix is not None:
            served = served.model_copy(update={"version": f"{version_prefix}:{rendered_digest(served)}"})
        return RenderedEntry(
            template=template,
            fragment=template.schema,
            bodies=bodies,
            input_order=tuple(order),
            sibling_prelude=sibling_prelude(inputs, order),
            served=served,
            cached_at=time.monotonic(),
        )

    async def _rendered(self, template: StateTemplate, stored: StoredTemplate) -> RenderedEntry:
        """``template``, validated from ``stored``, as its uses read it.

        Served from the rendered-template cache keyed ``(name, version, manager epoch, manager
        generation)`` while fresh; nothing is cached while the manager's cache is off. The served
        token ``"<version>:<epoch>.<generation>:<digest>"`` changes whenever the key does and
        whenever a re-render produces different text.
        """
        manager = tai42_app.storage.resource_manager
        epoch, generation = manager.epoch, manager.generation
        prefix = f"{stored.version}:{epoch}.{generation}"
        if not manager.cache_enabled:
            return await self._render_entry(template, stored.programs, stored.ownership.owner, prefix)
        key = (template.name, stored.version, epoch, generation)
        cached = self._rendered_cache.get(key, template_cache_settings().ttl)
        if cached is not None:
            return cached
        entry = await self._render_entry(template, stored.programs, stored.ownership.owner, prefix)
        self._rendered_cache.put(key, entry)
        return entry

    async def get_rendered_template(self, name: str) -> RenderedStateTemplate | None:
        """The stored template ``name`` rendered — every body as jq text, the input programs ordered."""
        self._ensure_available()
        stored = await self._stored_template(name)
        if stored is None:
            return None
        return (await self._rendered(await self._template_at(name, stored), stored)).served

    async def rendered_attachments(self, state: str) -> list[RenderedAttachment]:
        """Every attachment on ``state`` whose template stands, rendered, by template name; loud when undeclared.

        ``parameters`` are the effective ones.
        """
        self._ensure_available()
        entry = await self._catalog.catalog_entry(state)
        if entry is None:
            raise StateNotFoundError(f"no state declared as {state!r}")
        out: list[RenderedAttachment] = []
        for a in entry.attachments:
            if a.attached is None:
                continue
            template = await self._template_at(a.template, a.attached)
            rendered = await self._rendered(template, a.attached)
            out.append(
                RenderedAttachment(
                    state=state,
                    template=rendered.served,
                    path=list(a.path),
                    parameters=effective_parameters(template, copy.deepcopy(a.parameters)),
                    declarations=copy.deepcopy(a.declarations),
                    version=f"{entry.version}:{rendered.served.version}",
                )
            )
        return out

    async def render_template(self, doc: StateTemplateDocument) -> RenderedStateTemplate:
        """Render a candidate document that is not stored, validated as a store by the acting principal would.

        Never cached.
        """
        self._ensure_available()
        owner = creating_owner(STATE_TEMPLATE_KIND)
        async with bound_view(owner):
            write = await self._validated_template_write(doc, owner)
        return (await self._render_entry(write.template, write.programs, owner, None)).served
