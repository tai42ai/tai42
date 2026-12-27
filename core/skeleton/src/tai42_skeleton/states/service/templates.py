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
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

from psycopg import AsyncConnection
from tai42_contract.app import tai42_app
from tai42_contract.states.errors import (
    SchemaValidationError,
    StateNotFoundError,
    TemplateExistsError,
    TemplateInUseError,
    TemplateValidationError,
)
from tai42_contract.states.migration import StateMigration
from tai42_contract.states.models import StateTemplateDocument, WriteOrigin
from tai42_contract.states.pending import StateTemplateSaved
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
from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_settings import jq_settings
from tai42_kit.utils.render import resolve_schema_body

from tai42_skeleton.states.db import states_settings
from tai42_skeleton.states.outbox.drain import drain_state
from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.catalog import TemplateEntry
from tai42_skeleton.states.service.functions import AttachedPrograms, input_programs
from tai42_skeleton.states.service.migration import ProgramBinding, check_migration_program
from tai42_skeleton.states.service.rendered import RenderedEntry, rendered_digest
from tai42_skeleton.states.service.rows import _SCHEMA_BODY_ADAPTER, _resolve_state_schema
from tai42_skeleton.storage.references import assert_templates_usable
from tai42_skeleton.template.settings import template_cache_settings

#: The ``version`` a rendered candidate (a document not stored) carries.
CANDIDATE_VERSION = "candidate"


@dataclass(frozen=True, slots=True)
class _AttachmentRewrite:
    """One live attach under a template's new body: the parameters it then stores, the schema its state then has."""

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


class _TemplateMixin(_StatesServiceBase):
    async def _resolve_template_body(self, name: str, body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Resolve a stored template body's fragment ``schema`` to the plain fragment dict callers work on.

        The ``TemplatedText | dict`` union becomes the plain fragment dict
        :func:`validate_template` and every composition work on, returning
        ``(body_with_resolved_schema, was_by_id)``.

        An inline dict fragment is used as-is (``was_by_id`` False). A by-id (or inline
        templated) fragment is rendered and parsed to its schema (``was_by_id`` True); an
        unfetchable id, or a body that does not render to a JSON object, raises loudly naming the
        template. The stored body keeps the union — only this in-memory copy carries the resolved
        fragment.
        """
        typed = _SCHEMA_BODY_ADAPTER.validate_python(body.get("schema", {}))
        if not isinstance(typed, TemplatedText):
            return body, False
        fragment = await resolve_schema_body(f"template {name!r} schema", typed)
        return {**body, "schema": fragment}, True

    async def _template_at(
        self, name: str, version: int, body: dict[str, Any], programs: dict[str, str]
    ) -> StateTemplate:
        """The validated template ``name`` stored at ``version`` with ``body`` and its rendered ``programs``.

        An inline-fragment template is validated once per version and held in the catalog
        snapshot; a by-id fragment is resolved and validated on every call, so it always tracks
        the stored resource it names. A body that does not validate raises loudly.
        """
        template, _entry = await self._validated_entry(name, version, body, programs)
        return template

    async def _validated_entry(
        self, name: str, version: int, body: dict[str, Any], programs: dict[str, str]
    ) -> tuple[StateTemplate, TemplateEntry]:
        """The validated template ``name`` at ``version`` and the entry built for that version.

        The entry returned is the one for ``version`` even when a concurrent reader has since
        inserted a higher version, so the caller serves exactly the version it read.
        """
        cached = self._catalog.template_at(name, version)
        if cached is not None and cached.template is not None:
            return cached.template, cached
        resolved_body, by_id = await self._resolve_template_body(name, body)
        template = validate_template(resolved_body)
        entry = self._catalog.insert_template(
            name,
            TemplateEntry(version=version, body=body, programs=programs, template=None if by_id else template),
        )
        return template, entry

    async def _template_entry(self, name: str) -> TemplateEntry | None:
        """The template entry at the stored version (one ``SELECT version`` probe), or ``None`` when absent.

        On a miss the row is read and its entry served at the version that read returned, even when a
        concurrent reader in this process has since inserted a newer one.
        """
        version = await self._store.template_version(name)
        if version is None:
            self._catalog.drop_template(name)
            return None
        cached = self._catalog.template_at(name, version)
        if cached is not None:
            return cached
        row = await self._store.get_template(name)
        if row is None:
            self._catalog.drop_template(name)
            return None
        _template, entry = await self._validated_entry(name, int(row["version"]), row["body"], row["programs"])
        return entry

    async def _get_template_or_raise(self, name: str) -> StateTemplate:
        entry = await self._template_entry(name)
        if entry is None:
            raise StateNotFoundError(f"no template {name!r}")
        return await self._template_at(name, entry.version, entry.body, entry.programs)

    async def list_templates(self) -> list[StateTemplateDocument]:
        """A stored body the model refuses is a fault: the parse's ``ValidationError`` propagates."""
        self._ensure_available()
        return [StateTemplateDocument.model_validate(row["body"]) for row in await self._store.list_templates()]

    async def list_templates_catalog(self) -> list[dict[str, Any]]:
        """The template-catalog projection the ``GET /api/state-templates`` list serves.

        Each stored document plus ``attached_to`` (the number of states the template is
        attached on) and ``shipped_default`` (true when the template carries a seed
        ``shipped_hash`` — an unedited shipped default). The attach counts are one query
        over every template. A stored body the model refuses is a fault: the parse's
        ``ValidationError`` propagates.
        """
        self._ensure_available()
        counts = await self._store.attached_template_counts()
        catalog: list[dict[str, Any]] = []
        for row in await self._store.list_templates():
            document = StateTemplateDocument.model_validate(row["body"]).model_dump()
            document["attached_to"] = counts.get(row["name"], 0)
            document["shipped_default"] = row["shipped_hash"] is not None
            catalog.append(document)
        return catalog

    async def get_template(self, name: str) -> StateTemplateDocument | None:
        self._ensure_available()
        entry = await self._template_entry(name)
        if entry is None:
            return None
        await self._template_at(name, entry.version, entry.body, entry.programs)  # loud on a corrupt stored body
        return StateTemplateDocument.model_validate(entry.body)

    async def _validated_template_write(self, doc: StateTemplateDocument) -> TemplateWrite:
        """Validate a template document for storing.

        The fragment ``schema`` is the ``TemplatedText | dict`` union: a by-id fragment is resolved
        for structural validation and every ``check`` / ``template_jq`` / ``reconcile`` body, by id
        or inline, is rendered and compiled here, the point a stored resource can be fetched (an id that cannot
        be fetched or rendered fails loudly, naming the template). A ``template_jq`` program's text rendered here,
        as the writer, is the one stored and run. The stored body is the canonical
        document carrying the ORIGINAL union fragment, so a read serves a by-id reference back unchanged.
        Every id the document names that the store lacks raises :class:`TemplateValidationError` first.
        """
        await assert_templates_usable(state_template_template_refs(doc), TemplateValidationError)
        body = doc.model_dump(by_alias=True)
        resolved_body, _by_id = await self._resolve_template_body(doc.name, body)
        template = validate_template(resolved_body)
        rendered: dict[int, str] = {}

        async def render(text: TemplatedText) -> str:
            rendered[id(text)] = await tai42_app.storage.resource_manager.render_templated_text(text)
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
        before_write: Callable[[], Awaitable[object]] | None = None,
        migration: StateMigration | None = None,
        origin: WriteOrigin | None = None,
    ) -> StateTemplateSaved:
        """Store one template document, as :meth:`put_templates` stores a set.

        ``migration`` rewrites the records of every state the template is attached to: its program reads the
        attached subtree as the template's other programs do (``$parameters``, ``$declarations`` and the new
        document's sibling defs bound) and returns the new one, and each rewrite's ledger row is completed from
        ``origin``. A program that does not compile raises
        :class:`~tai42_contract.states.errors.MigrationProgramError`, attached or not.
        """
        return (
            await self._write_templates(
                [doc], replace=replace, before_write=before_write, migration=migration, origin=origin
            )
        )[0]

    async def put_templates(
        self,
        docs: Sequence[StateTemplateDocument],
        *,
        replace: bool,
        before_write: Callable[[], Awaitable[object]] | None = None,
    ) -> list[StateTemplateDocument]:
        """Store a set of template documents as one write, validating every live attach before it.

        Every document is validated first; a set where any refuses raises one
        :class:`TemplateValidationError` naming each refused document (a set of one raises its own), and nothing
        is written. Then, under the attachments lock so what the validators judge cannot change before the write,
        every registered attach validator runs over each live attach of each template, the state's effective schema
        composed with every template of the set at its new body (a raise leaves every stored document untouched);
        overwriting an existing name without ``replace`` raises :class:`TemplateExistsError`. Every attached
        state's pending saves are applied, then one transaction writes the documents and changes each attached
        state's schema, which refuses for the records it does not fit and names the state
        (:meth:`apply_schema_change`). ``before_write`` runs once inside that transaction, after every check has
        passed: a raise from it leaves every document as it was.
        """
        return [
            saved.template for saved in await self._write_templates(docs, replace=replace, before_write=before_write)
        ]

    async def _write_templates(
        self,
        docs: Sequence[StateTemplateDocument],
        *,
        replace: bool,
        before_write: Callable[[], Awaitable[object]] | None,
        migration: StateMigration | None = None,
        origin: WriteOrigin | None = None,
    ) -> list[StateTemplateSaved]:
        """The write :meth:`put_template` and :meth:`put_templates` share."""
        self._ensure_available()
        validated = await self._validated_template_set(docs)
        written = {write.template.name: write.template for write in validated}
        template_docs = {write.template.name: StateTemplateDocument.model_validate(write.body) for write in validated}
        preludes: dict[str, str] = {}
        if migration is not None:
            for write in validated:
                name = write.template.name
                preludes[name] = (await self._render_entry(write.template, write.programs, None)).sibling_prelude
                await check_migration_program(
                    f"template {name!r}",
                    migration,
                    ProgramBinding(parameters={}, declarations={}, prelude=preludes[name]),
                )
        versions: dict[str, int] = {}
        migrated = dict.fromkeys(written, 0)
        async with self.attachments_lock():
            for name in written:
                await self.refuse_existing_template(name, replace=replace)
            rewrites: list[_AttachmentRewrite] = []
            for name, template in written.items():
                rewrites.extend(await self._attachment_rewrites(template, template_docs[name], written))
            await self._refuse_functions_of(validated, rewrites)
            rewrites.sort(key=lambda item: (item.state, item.template))
            states = sorted({item.state for item in rewrites})
            deadline = time.monotonic() + states_settings().outbox_drain_timeout_seconds
            held = {
                state: await drain_state(self, state, deadline, held="count", scan="template replace")
                for state in states
            }
            # One transaction: every attached declaration is locked (sorted order) before a template
            # row changes, and each attachment rewrite bumps its declaration's version, so no reader
            # sees a new template with an attached declaration's old version.
            async with self._store.begin() as conn:
                await self._store.lock_declarations(states, conn=conn)
                for write in validated:
                    versions[write.template.name] = await self._store.upsert_template(
                        write.template.name, write.body, None, programs=write.programs, conn=conn
                    )
                for item in rewrites:
                    saved = await self.apply_schema_change(
                        item.change,
                        write_row=partial(self._write_attachment_parameters, item),
                        held_saves=held[item.state],
                        migration=migration,
                        binding=ProgramBinding(
                            path=tuple(item.path),
                            parameters=item.parameters,
                            declarations=item.declarations,
                            prelude=preludes.get(item.template, ""),
                        ),
                        origin=origin,
                        conn=conn,
                    )
                    migrated[item.template] += saved.migrated or 0
                if before_write is not None:
                    await before_write()
        return [
            StateTemplateSaved(
                template=template_docs[name],
                version=versions[name],
                migrated=None if migration is None else migrated[name],
            )
            for name in written
        ]

    async def _refuse_functions_of(self, writes: Sequence[TemplateWrite], rewrites: list[_AttachmentRewrite]) -> None:
        """Refuse the write when a program of it makes a jq function another attachment makes, naming both."""
        inputs = {one.template.name: input_programs(one.body.get("template_jq"), one.programs) for one in writes}
        attached = [
            AttachedPrograms(
                state=item.state,
                template=item.template,
                path=tuple(item.path),
                parameters=item.parameters,
                declarations=item.declarations,
                programs=inputs[item.template],
            )
            for item in rewrites
        ]
        try:
            await self._refuse_shared_functions(attached, replaced=inputs.keys())
        except JqLibraryError as exc:
            raise TemplateValidationError(str(exc)) from exc

    async def _write_attachment_parameters(self, item: _AttachmentRewrite, conn: AsyncConnection[Any]) -> None:
        """The attachment row a template replace writes: its effective parameters under the new body."""
        await self._store.update_attachment_parameters(item.state, item.template, item.parameters, conn=conn)

    async def _validated_template_set(self, docs: Sequence[StateTemplateDocument]) -> list[TemplateWrite]:
        """Every document of one write validated, or one :class:`TemplateValidationError` naming each refused one.

        A name given twice refuses the set; a set of one raises its document's own error.
        """
        repeated = sorted(name for name, count in Counter(doc.name for doc in docs).items() if count > 1)
        if repeated:
            raise TemplateValidationError(f"template(s) {repeated} appear more than once in one write")
        validated: list[TemplateWrite] = []
        refused: list[tuple[str, TemplateValidationError]] = []
        for doc in docs:
            try:
                validated.append(await self._validated_template_write(doc))
            except TemplateValidationError as exc:
                refused.append((doc.name, exc))
        if not refused:
            return validated
        if len(docs) == 1:
            raise refused[0][1]
        first = refused[0][1]
        raise TemplateValidationError("; ".join(f"template {name!r}: {exc}" for name, exc in refused)) from first

    async def _attachment_rewrites(
        self, template: StateTemplate, template_doc: StateTemplateDocument, written: dict[str, StateTemplate]
    ) -> list[_AttachmentRewrite]:
        """What a write of ``template`` at its new body makes of each of its live attaches.

        Each attach's state composes its effective schema with every template of the write, ``written``, at its new
        body. An attach that no longer validates raises :class:`TemplateInUseError` naming it.
        """
        rewrites: list[_AttachmentRewrite] = []
        for row in await self._store.list_attachments_of_template(template.name):
            attachment_declarations = dict(row["declarations"] or {})
            resolved = effective_parameters(template, dict(row["parameters"] or {}))
            try:
                await self._validate_attach_values(template, resolved, attachment_declarations)
                effective = compose_effective_schema(
                    await _resolve_state_schema(
                        f"state {row['state']!r} schema", (await self._require_declaration(row["state"]))["schema"]
                    ),
                    [(m, p, pa) for m, p, pa, _d in await self._load_state_attachments(row["state"], override=written)],
                )
                await self._run_attach_validators(
                    row["state"], list(row["path"]), template_doc, attachment_declarations, effective
                )
            except (TemplateValidationError, SchemaValidationError) as exc:
                raise TemplateInUseError(
                    f"template {template.name!r} cannot be replaced: its attach on state {row['state']!r} "
                    f"no longer validates: {exc}"
                ) from exc
            rewrites.append(
                _AttachmentRewrite(
                    state=row["state"],
                    template=template.name,
                    path=list(row["path"]),
                    parameters=resolved,
                    declarations=attachment_declarations,
                    effective_schema=effective,
                )
            )
        return rewrites

    async def refuse_existing_template(self, name: str, *, replace: bool) -> None:
        """Raise :class:`TemplateExistsError` when a template ``name`` is stored and ``replace`` is not set."""
        self._ensure_available()
        if not replace and await self._store.get_template(name) is not None:
            raise TemplateExistsError(f"template {name!r} already exists — upload with replace=true to overwrite it")

    async def delete_template(self, name: str, *, before_delete: Callable[[], Awaitable[object]] | None = None) -> None:
        """Delete a template document; refused while it is attached.

        Runs under the attachments lock, so no attach or template write lands between the checks and the
        delete. ``before_delete`` runs under the same lock once the document is found and not attached, before
        it is deleted; a raise from it leaves the document stored.
        """
        self._ensure_available()
        async with self.attachments_lock():
            if await self._store.get_template(name) is None:
                raise StateNotFoundError(f"no template {name!r}")
            attachments = await self._store.list_attachments_of_template(name)
            if attachments:
                states = ", ".join(sorted(m["state"] for m in attachments))
                raise TemplateInUseError(f"template {name!r} is attached on state(s) {states} — detach it first")
            if before_delete is not None:
                await before_delete()
            await self._store.delete_template(name)

    # -- rendered templates ----------------------------------------------------
    async def _render_body(self, template: StateTemplate, where: str, text: TemplatedText) -> str:
        try:
            return await tai42_app.storage.resource_manager.render_templated_text(text)
        except TemplateRenderError as exc:
            raise TemplateValidationError(f"template {template.name!r} {where} {exc}") from exc

    async def _render_entry(
        self, template: StateTemplate, programs: Mapping[str, str], version_prefix: str | None
    ) -> RenderedEntry:
        """Render the declarations check of ``template`` and order its input programs.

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
            check = await self._render_body(template, "declarations check", template.declarations.check)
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
            declarations_check=check,
            input_order=tuple(order),
            sibling_prelude=sibling_prelude(inputs, order),
            served=served,
            cached_at=time.monotonic(),
        )

    async def _rendered(self, template: StateTemplate, programs: Mapping[str, str], version: int) -> RenderedEntry:
        """``template`` (stored at ``version`` with its rendered ``programs``) as its uses read it.

        Served from the rendered-template cache keyed ``(name, version, manager epoch, manager
        generation)`` while fresh; nothing is cached while the manager's cache is off. The served
        token ``"<version>:<epoch>.<generation>:<digest>"`` changes whenever the key does and
        whenever a re-render produces different text.
        """
        manager = tai42_app.storage.resource_manager
        epoch, generation = manager.epoch, manager.generation
        prefix = f"{version}:{epoch}.{generation}"
        if not manager.cache_enabled:
            return await self._render_entry(template, programs, prefix)
        key = (template.name, version, epoch, generation)
        cached = self._rendered_cache.get(key, template_cache_settings().ttl)
        if cached is not None:
            return cached
        entry = await self._render_entry(template, programs, prefix)
        self._rendered_cache.put(key, entry)
        return entry

    async def get_rendered_template(self, name: str) -> RenderedStateTemplate | None:
        """The stored template ``name`` rendered — every body as jq text, the input programs ordered."""
        self._ensure_available()
        entry = await self._template_entry(name)
        if entry is None:
            return None
        template = await self._template_at(name, entry.version, entry.body, entry.programs)
        return (await self._rendered(template, entry.programs, entry.version)).served

    async def rendered_attachments(self, state: str) -> list[RenderedAttachment]:
        """Every attachment on ``state`` with its rendered template, ordered by template name; loud when undeclared."""
        self._ensure_available()
        entry = await self._catalog.catalog_entry(state)
        if entry is None:
            raise StateNotFoundError(f"no state declared as {state!r}")
        out: list[RenderedAttachment] = []
        for a in entry.attachments:
            template = await self._template_at(a.template, a.template_version, a.body, a.programs)
            rendered = await self._rendered(template, a.programs, a.template_version)
            out.append(
                RenderedAttachment(
                    state=state,
                    template=rendered.served,
                    path=list(a.path),
                    parameters=copy.deepcopy(a.parameters),
                    declarations=copy.deepcopy(a.declarations),
                    version=f"{entry.version}:{rendered.served.version}",
                )
            )
        return out

    async def render_template(self, doc: StateTemplateDocument) -> RenderedStateTemplate:
        """Render a candidate document that is not stored, validated as a store would (never cached)."""
        self._ensure_available()
        write = await self._validated_template_write(doc)
        return (await self._render_entry(write.template, write.programs, None)).served
