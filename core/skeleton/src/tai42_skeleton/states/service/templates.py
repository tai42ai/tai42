"""The template lifecycle, the version-keyed template entries and the rendered-template facet reads.

Stores and serves template documents. A template is validated once per stored ``version`` (an
inline fragment's validated template is held in the catalog snapshot; a by-id fragment is
resolved through the resource manager on use, so it follows the stored resource). A save renders
and compiles every by-id ``check`` / ``template_jq`` / ``reconcile`` body — the point a stored
resource can be fetched — re-validates every live attach, and writes the template with every
attached declaration's version bump in one transaction. The rendered template (every body as jq
text, the input programs ordered) is served from the rendered-template cache.
"""

from __future__ import annotations

import copy
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from pydantic import ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.states.errors import (
    SchemaValidationError,
    StateNotFoundError,
    TemplateExistsError,
    TemplateInUseError,
    TemplateValidationError,
)
from tai42_contract.states.models import StateTemplateDocument
from tai42_contract.states.rendered import (
    RenderedAttachment,
    RenderedStateTemplate,
    RenderedTemplateDeclarations,
    RenderedTemplateJq,
)
from tai42_contract.template import TemplatedText, TemplateRenderError
from tai42_kit.states.template_jq import TemplateJqCompileError, compile_template_jq, input_order, template_jq_prelude
from tai42_kit.utils.data.jq_errors import JqProgramError
from tai42_kit.utils.data.jq_util import compile_check
from tai42_kit.utils.render import resolve_schema_body

from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.catalog import TemplateEntry
from tai42_skeleton.states.service.rendered import RenderedEntry, rendered_digest
from tai42_skeleton.states.service.rows import _SCHEMA_BODY_ADAPTER, _resolve_state_schema
from tai42_skeleton.states.template_refs import state_template_template_refs
from tai42_skeleton.states.templates import (
    DECLARATIONS_CHECK_VARIABLES,
    RECONCILE_JQ_VARIABLES,
    StateTemplate,
    compose_effective_schema,
    validate_template,
)
from tai42_skeleton.states.templates.jq import template_jq_refusal
from tai42_skeleton.template.references import assert_templates_stored
from tai42_skeleton.template.settings import template_cache_settings

#: The ``version`` a rendered candidate (a document not stored) carries.
CANDIDATE_VERSION = "candidate"


def _document(body: dict[str, Any]) -> StateTemplateDocument:
    """A stored template body as its typed document; a body the model refuses is a loud template error."""
    try:
        return StateTemplateDocument.model_validate(body)
    except ValidationError as exc:
        raise TemplateValidationError(str(exc)) from exc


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

    async def _template_at(self, name: str, version: int, body: dict[str, Any]) -> StateTemplate:
        """The validated template ``name`` stored at ``version`` with ``body``.

        An inline-fragment template is validated once per version and held in the catalog
        snapshot; a by-id fragment is resolved and validated on every call, so it always tracks
        the stored resource it names. A body that does not validate raises loudly.
        """
        template, _entry = await self._validated_entry(name, version, body)
        return template

    async def _validated_entry(
        self, name: str, version: int, body: dict[str, Any]
    ) -> tuple[StateTemplate, TemplateEntry]:
        """The validated template ``name`` at ``version`` and the entry built for that version.

        The entry returned is the one for ``version`` even when a concurrent reader has since
        inserted a higher version, so the caller serves exactly the version it read.
        """
        cached = self._catalog.template_at(name, version)
        if cached is not None and cached.template is not None:
            return cached.template, cached
        resolved_body, by_id = await self._resolve_template_body(name, body)
        template = await validate_template(resolved_body)
        entry = self._catalog.insert_template(
            name, TemplateEntry(version=version, body=body, template=None if by_id else template)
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
        _template, entry = await self._validated_entry(name, int(row["version"]), row["body"])
        return entry

    async def _get_template_or_raise(self, name: str) -> StateTemplate:
        entry = await self._template_entry(name)
        if entry is None:
            raise StateNotFoundError(f"no template {name!r}")
        return await self._template_at(name, entry.version, entry.body)

    async def list_templates(self) -> list[StateTemplateDocument]:
        self._ensure_available()
        return [_document(row["body"]) for row in await self._store.list_templates()]

    async def list_templates_catalog(self) -> list[dict[str, Any]]:
        """The template-catalog projection the ``GET /api/state-templates`` list serves.

        Each stored document plus ``attached_to`` (the number of states the template is
        attached on) and ``shipped_default`` (true when the template carries a seed
        ``shipped_hash`` — an unedited shipped default). The attach counts are one query
        over every template.
        """
        self._ensure_available()
        counts = await self._store.attached_template_counts()
        catalog: list[dict[str, Any]] = []
        for row in await self._store.list_templates():
            document = _document(row["body"]).model_dump()
            document["attached_to"] = counts.get(row["name"], 0)
            document["shipped_default"] = row["shipped_hash"] is not None
            catalog.append(document)
        return catalog

    async def get_template(self, name: str) -> StateTemplateDocument | None:
        self._ensure_available()
        entry = await self._template_entry(name)
        if entry is None:
            return None
        await self._template_at(name, entry.version, entry.body)  # loud on a corrupt stored body
        return _document(entry.body)

    @staticmethod
    async def _compile_by_id_declarations_check(template: StateTemplate) -> None:
        """Render and compile a by-id declarations ``check`` at the save door.

        The save door is the point that can fetch the stored resource an inline compile in
        :func:`validate_template` cannot. An id that cannot be fetched or rendered fails the
        save loudly, naming the field and the id; a rendered jq that does not compile is the same loud template
        error validate raises for inline jq.
        """
        if template.declarations is None:
            return
        check = template.declarations.check
        if check is None or check.id is None:
            return
        try:
            rendered = await tai42_app.storage.resource_manager.render_templated_text(check)
        except TemplateRenderError as exc:
            raise TemplateValidationError(f"template {template.name!r} declarations check {exc}") from exc
        try:
            await compile_check(rendered, variables=DECLARATIONS_CHECK_VARIABLES)
        except JqProgramError as exc:
            raise TemplateValidationError(
                f"template {template.name!r} declarations check is not a valid jq expression: {exc}"
            ) from exc

    async def _render_program_body_at_save(
        self, template: StateTemplate, program_name: str, text: TemplatedText
    ) -> str:
        """Render one ``template_jq`` program body at the save door.

        The save door is the point that can fetch a stored resource an inline compile in
        :func:`validate_template` cannot. An id that cannot be fetched or rendered fails the
        save loudly naming the program and the id.
        """
        try:
            return await tai42_app.storage.resource_manager.render_templated_text(text)
        except TemplateRenderError as exc:
            raise TemplateValidationError(f"template {template.name!r} template_jq {program_name!r} {exc}") from exc

    async def _compile_by_id_template_jq(self, template: StateTemplate) -> None:
        """Render and compile a by-id ``template_jq`` program at the save door.

        When a program body is by-id, every program is rendered (the sibling prelude needs
        each input body) and compiled by the kit's rule
        (:func:`~tai42_kit.states.template_jq.compile_template_jq`); an id that cannot be fetched or
        rendered fails the save loudly naming the program and the id, and a rendered jq that does not compile
        is the same loud template error validate raises for inline jq. An all-inline
        section is already compiled by :func:`validate_template`, so this is a no-op for it.
        """
        programs = template.template_jq
        if not programs or all(p.jq.content is not None for p in programs.values()):
            return
        rendered = {name: await self._render_program_body_at_save(template, name, p.jq) for name, p in programs.items()}
        try:
            await compile_template_jq(programs, rendered)
        except TemplateJqCompileError as exc:
            raise TemplateValidationError(f"template {template.name!r} {template_jq_refusal(exc)}") from exc

    async def _compile_by_id_reconcile(self, template: StateTemplate) -> None:
        """Render and compile a by-id ``reconcile`` program at the save door.

        The save door is the point that can fetch a stored resource an inline compile in
        :func:`validate_template` cannot. An id that cannot be fetched or rendered fails the
        save loudly naming the program and the id; a rendered jq that does not compile is the
        same loud template error validate raises for inline jq. An inline program is already compiled
        by :func:`validate_template`.
        """
        if template.reconcile is None:
            return
        for label, text in (
            ("orphans", template.reconcile.orphans),
            ("close", template.reconcile.close),
            ("resolutions", template.reconcile.resolutions),
        ):
            if text.id is None:
                continue
            try:
                rendered = await tai42_app.storage.resource_manager.render_templated_text(text)
            except TemplateRenderError as exc:
                raise TemplateValidationError(f"template {template.name!r} reconcile {label} {exc}") from exc
            try:
                await compile_check(rendered, variables=RECONCILE_JQ_VARIABLES[label])
            except JqProgramError as exc:
                raise TemplateValidationError(
                    f"template {template.name!r} reconcile {label} is not a valid jq expression: {exc}"
                ) from exc

    async def _validated_template_write(self, doc: StateTemplateDocument) -> tuple[StateTemplate, dict[str, Any]]:
        """Validate a template document for storing: ``(template, stored_body)``.

        The fragment ``schema`` is the ``TemplatedText | dict`` union: a by-id fragment is resolved
        for structural validation and every by-id ``check`` / ``template_jq`` / ``reconcile`` body is
        rendered and compiled here, the point a stored resource can be fetched (an id that cannot
        be fetched or rendered fails loudly, naming the template). The stored body is the canonical
        document carrying the ORIGINAL union fragment, so a read serves a by-id reference back unchanged.
        Every id the document names that the store lacks raises :class:`TemplateValidationError` first.
        """
        from tai42_skeleton.app import instance

        await assert_templates_stored(
            instance.app.storage.provider, state_template_template_refs(doc), TemplateValidationError
        )
        body = doc.model_dump(by_alias=True)
        resolved_body, _by_id = await self._resolve_template_body(doc.name, body)
        template = await validate_template(resolved_body)
        await self._compile_by_id_declarations_check(template)
        await self._compile_by_id_template_jq(template)
        await self._compile_by_id_reconcile(template)
        return template, {**template.to_document(), "schema": body["schema"]}

    async def jq_library_referee(self, changes: Mapping[str, str | None]) -> list[str]:
        """The state store's jq library referee: one line per stored template a library write breaks.

        Called with the written library pinned as the current one, every stored template's programs compile again
        as its save compiled them, except the templates whose own jq file the write names: the door that names a
        template's file installs or removes that template's document in the same write. A template whose program
        does not compile is one line naming it and its first failing program; any other failure raises. ``[]`` when
        the states feature is off.
        """
        from tai42_skeleton.jq_library import template_name
        from tai42_skeleton.states import service as _pkg

        if not _pkg.states_store_configured():
            return []
        own = {template_name(file_id) for file_id in changes}
        broken: list[str] = []
        for row in await self._store.list_templates():
            name, body = row["name"], row["body"]
            if name in own:
                continue
            try:
                resolved_body, _by_id = await self._resolve_template_body(name, body)
                template = await validate_template(resolved_body)
                await self._compile_by_id_declarations_check(template)
                await self._compile_by_id_template_jq(template)
                await self._compile_by_id_reconcile(template)
            except TemplateValidationError as exc:
                if not isinstance(exc.__cause__, JqProgramError):
                    raise
                broken.append(f"state template {name!r}: {exc}")
        return broken

    async def put_template(
        self,
        doc: StateTemplateDocument,
        *,
        replace: bool,
        before_write: Callable[[], Awaitable[object]] | None = None,
    ) -> StateTemplateDocument:
        """Store one template document: :meth:`put_templates` of the set holding ``doc`` alone."""
        return (await self.put_templates([doc], replace=replace, before_write=before_write))[0]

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
        overwriting an existing name without ``replace`` raises :class:`TemplateExistsError`. ``before_write`` runs
        once under the same lock after every check has passed, before the documents are written in one transaction.
        """
        self._ensure_available()
        validated = await self._validated_template_set(docs)
        written = {template.name: template for template, _body in validated}
        template_docs = [StateTemplateDocument.model_validate(stored_body) for _template, stored_body in validated]
        async with self.attachments_lock():
            for template, _body in validated:
                await self.refuse_existing_template(template.name, replace=replace)
            rewrites: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
            for (template, _body), template_doc in zip(validated, template_docs, strict=True):
                rewrites.extend(await self._attachment_rewrites(template, template_doc, written))
            rewrites.sort(key=lambda item: (item[0], item[1]))
            if before_write is not None:
                await before_write()
            # One transaction: every attached declaration is locked (sorted order) before a template
            # row changes, and each attachment rewrite bumps its declaration's version, so no reader
            # sees a new template with an attached declaration's old version.
            async with self._store.begin() as conn:
                await self._store.lock_declarations(sorted({state for state, *_rest in rewrites}), conn=conn)
                for template, stored_body in validated:
                    await self._store.upsert_template(template.name, stored_body, None, conn=conn)
                for state, name, resolved, effective in rewrites:
                    await self._store.update_attachment_parameters(
                        state, name, resolved, effective_schema=effective, conn=conn
                    )
            return template_docs

    async def _validated_template_set(
        self, docs: Sequence[StateTemplateDocument]
    ) -> list[tuple[StateTemplate, dict[str, Any]]]:
        """Every document of one write validated, or one :class:`TemplateValidationError` naming each refused one.

        A name given twice refuses the set; a set of one raises its document's own error.
        """
        repeated = sorted(name for name, count in Counter(doc.name for doc in docs).items() if count > 1)
        if repeated:
            raise TemplateValidationError(f"template(s) {repeated} appear more than once in one write")
        validated: list[tuple[StateTemplate, dict[str, Any]]] = []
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
    ) -> list[tuple[str, str, dict[str, Any], dict[str, Any]]]:
        """``(state, template, parameters, effective schema)`` per live attach of ``template`` at its new body.

        Each attach's state composes its effective schema with every template of the write, ``written``, at its new
        body. An attach that no longer validates raises :class:`TemplateInUseError` naming it.
        """
        rewrites: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
        for row in await self._store.list_attachments_of_template(template.name):
            attachment_declarations = dict(row["declarations"] or {})
            resolved = self._effective_parameters(template, dict(row["parameters"] or {}))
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
            rewrites.append((row["state"], template.name, resolved, effective))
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

    async def _render_entry(self, template: StateTemplate, version_prefix: str | None) -> RenderedEntry:
        """Render every program body and the declarations check of ``template`` and order the input programs.

        A stored template's served ``version`` is ``"<version_prefix>:<digest>"``, the digest taken
        over everything this render produced; a candidate (``version_prefix`` ``None``) carries
        :data:`CANDIDATE_VERSION`.
        """
        bodies = {
            name: await self._render_body(template, f"template_jq {name!r}", program.jq)
            for name, program in template.template_jq.items()
        }
        inputs = {name: bodies[name] for name, program in template.template_jq.items() if program.purpose == "input"}
        order = input_order(inputs)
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
            sibling_prelude=template_jq_prelude(inputs),
            served=served,
            cached_at=time.monotonic(),
        )

    async def _rendered(self, template: StateTemplate, version: int) -> RenderedEntry:
        """``template`` (stored at ``version``) rendered through the current resource manager.

        Served from the rendered-template cache keyed ``(name, version, manager epoch, manager
        generation)`` while fresh; nothing is cached while the manager's cache is off. The served
        token ``"<version>:<epoch>.<generation>:<digest>"`` changes whenever the key does and
        whenever a re-render produces different text.
        """
        manager = tai42_app.storage.resource_manager
        epoch, generation = manager.epoch, manager.generation
        prefix = f"{version}:{epoch}.{generation}"
        if not manager.cache_enabled:
            return await self._render_entry(template, prefix)
        key = (template.name, version, epoch, generation)
        cached = self._rendered_cache.get(key, template_cache_settings().ttl)
        if cached is not None:
            return cached
        entry = await self._render_entry(template, prefix)
        self._rendered_cache.put(key, entry)
        return entry

    async def get_rendered_template(self, name: str) -> RenderedStateTemplate | None:
        """The stored template ``name`` rendered — every body as jq text, the input programs ordered."""
        self._ensure_available()
        entry = await self._template_entry(name)
        if entry is None:
            return None
        template = await self._template_at(name, entry.version, entry.body)
        return (await self._rendered(template, entry.version)).served

    async def rendered_attachments(self, state: str) -> list[RenderedAttachment]:
        """Every attachment on ``state`` with its rendered template, ordered by template name; loud when undeclared."""
        self._ensure_available()
        entry = await self._catalog.catalog_entry(state)
        if entry is None:
            raise StateNotFoundError(f"no state declared as {state!r}")
        out: list[RenderedAttachment] = []
        for a in entry.attachments:
            template = await self._template_at(a.template, a.template_version, a.body)
            rendered = await self._rendered(template, a.template_version)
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
        template, _stored_body = await self._validated_template_write(doc)
        return (await self._render_entry(template, None)).served
