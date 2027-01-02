"""The states section's restore of its configuration rows: templates, declarations and attachments.

A restore writes the rows as the backup holds them, the declarations' composed ``effective_schema`` and each row's
owner among them, and renders no stored text a body names or includes: a restore is no principal's use of one. It
proves every rule that needs no such render — each row's shape, each stored id a recorded stored file, a template's
document checks (and its fragment's where the fragment is inline), its ``template_jq`` programs, compiled as the
rendered texts the backup holds, and its other bodies that read no stored text, rendered and compiled, all in its
archived owner's view of the jq library the restore leaves, a declaration's effective and inline base schemas, the
records rules over the stored and restored effective schemas, an attachment's values against its template document and
the registered attach validators — and composes nothing; the composition is the live doors'. A body that reads a stored
text is rendered and compiled where it runs, as its user.

The store keeps ``effective_schema == compose(base, the state's attachments)``. The restore keeps it
without composing by landing a state only as its backup composition: a payload state lands only
when every attachment the target holds on it is in the payload and every attachment of it lands; a
payload template whose body differs from the target's lands only when every target state attaching
it is in the payload and lands. A refused row refuses every row whose composition it enters, to a
fixpoint, each refusal naming its reason or the row it fell with; every row the refusal does not
reach lands. The surviving rows are written in one transaction under the declaration locks.

Under the ``skip`` import mode a template or declaration the target holds is left as stored, with every
attachment on such a state, unchecked; a payload attachment the kept state does not hold is refused,
since landing it would change the kept composition. A kept template whose body equals the payload's is
unchanged to the closure; one whose body differs refuses every attachment the restore would write on it,
and so every payload state attaching it, since the backup's composition of that state is not the one the
target keeps.

A template's ``id`` is the target's own: a stored template keeps it, a new one draws it. An attachment the archive
holds as made to its archived template is made to the record that stands under the name after the restore; one made to
a record gone before the backup keeps that record's id.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from time import monotonic
from typing import TYPE_CHECKING, Any

from psycopg import AsyncConnection
from tai42_contract.app import tai42_app
from tai42_contract.states.errors import StatesError, TemplateValidationError
from tai42_contract.states.models import StateDeclaration
from tai42_contract.states.ownership import STATE_KIND, STATE_TEMPLATE_KIND, StateTemplateOwnership
from tai42_contract.template import TemplatedText
from tai42_contract.tools import TemplateRef
from tai42_kit.states.schema_change_rules import SchemaChange
from tai42_kit.states.schema_rules import validate_schema
from tai42_kit.states.template_refs import declaration_template_refs, state_template_template_refs
from tai42_kit.states.templates.attach_rules import (
    effective_parameters,
    evaluate_declarations_check,
    validate_attach_declarations_schema,
    validate_effective_parameters,
)
from tai42_kit.states.templates.programs import ProgramRender, compile_programs_reading_no_stored_text
from tai42_kit.states.templates.validate import validate_template_document, validate_template_fragment
from tai42_kit.template.stored_names import reads_stored_text, stored_ids_named
from tai42_kit.utils.data.jq_library import JqLibrary
from tai42_kit.utils.data.jq_library_provider import pinned

from tai42_skeleton.jq_library.holder import view_for
from tai42_skeleton.ownership.owner_write import records_held
from tai42_skeleton.ownership.record_lock import lock_owned_records
from tai42_skeleton.states.archived_rows import (
    AttachmentRow,
    DeclarationRow,
    TemplateRow,
    attachment_row,
    declaration_row,
    template_row,
)
from tai42_skeleton.states.db import states_settings
from tai42_skeleton.states.outbox.drain import drain_state
from tai42_skeleton.states.restored_library import restored_library
from tai42_skeleton.states.service.declarations import removed_kinds_check
from tai42_skeleton.states.service.schema_change import change_decision
from tai42_skeleton.states.store.held_saves import HeldUnderLock
from tai42_skeleton.storage.references import assert_templates_recorded
from tai42_skeleton.template.stored_uses import held_by

if TYPE_CHECKING:
    from tai42_skeleton.states.service.service import StatesService

# What a malformed or refused row raises: the state store's own error family plus the shape errors
# a hand-edited payload produces.
_ROW_ERRORS = (StatesError, KeyError, TypeError, ValueError)

type _AttachmentKey = tuple[str, str]


@dataclass
class _Rows:
    """The payload's configuration rows that passed their own checks, by key."""

    templates: dict[str, TemplateRow] = field(default_factory=dict)
    declarations: dict[str, DeclarationRow] = field(default_factory=dict)
    attachments: dict[_AttachmentKey, AttachmentRow] = field(default_factory=dict)


@dataclass
class _Kept:
    """The payload rows the ``skip`` mode leaves as the target stores them."""

    templates: dict[str, TemplateRow] = field(default_factory=dict)
    """Each kept template as stored, by name."""
    declarations: set[str] = field(default_factory=set)
    attachments: set[_AttachmentKey] = field(default_factory=set)


@dataclass
class _Refusals:
    """The refused rows of each kind, each with the reason its report line gives."""

    templates: dict[str, str] = field(default_factory=dict)
    declarations: dict[str, str] = field(default_factory=dict)
    attachments: dict[_AttachmentKey, str] = field(default_factory=dict)


@dataclass
class _Decision:
    """What a restore of the payload does: the rows it writes, the rows it keeps, the rows it refuses."""

    rows: _Rows = field(default_factory=_Rows)
    kept: _Kept = field(default_factory=_Kept)
    refused: _Refusals = field(default_factory=_Refusals)
    archived_ids: dict[str, str] = field(default_factory=dict)
    """The ``id`` the archive holds of each payload template, kept or to write."""
    differing_templates: dict[str, str] = field(default_factory=dict)
    """The payload templates the target holds with another document, each with its stored record's id."""


async def restore_configuration(
    service: StatesService, payload: dict[str, Any], report: dict[str, Any], *, overwrite: bool
) -> None:
    """Restore the payload's template, declaration and attachment rows onto ``service``'s store, tallying ``report``.

    ``report`` is the section's per-entity tally (``templates`` / ``declarations`` / ``attachments``
    with ``created`` / ``updated`` / ``skipped_existing`` / ``failed``) and its ``errors`` list;
    ``overwrite`` is the import mode. The record of each archived state and template is held under its lock, and the
    attachments lock, over the checks and the write, so no door binding saved meanwhile meets an attachment its own
    checks never read.
    """
    service._ensure_available()
    async with _records_held(payload), service.attachments_lock():
        decision = await _decide(service, payload, overwrite=overwrite)
        existed = await _existing(service, decision.rows)
        await _write(service, decision)
    _tally(report, decision, existed)


@asynccontextmanager
async def _records_held(payload: dict[str, Any]) -> AsyncIterator[None]:
    """Hold the record of each state and template ``payload`` names under its lock for the body."""
    async with records_held(STATE_KIND, _names(payload, "declarations")) as share:
        if share is not None:
            await lock_owned_records(share.connection, STATE_TEMPLATE_KIND.key, _names(payload, "templates"))
        yield


def _names(payload: dict[str, Any], kind: str) -> list[str]:
    entries = [entry for entry in payload.get(kind) or [] if isinstance(entry, dict)]
    return [entry["name"] for entry in entries if isinstance(entry.get("name"), str)]


async def _decide(service: StatesService, payload: dict[str, Any], *, overwrite: bool) -> _Decision:
    """Every row's checks, the ``skip`` mode's kept rows and the composition closure; nothing is written."""
    decision = _Decision()
    await _read_templates(service, payload, decision, overwrite=overwrite)
    await _check_declarations(service, payload, decision, overwrite=overwrite)
    await _read_attachments(service, payload, decision)
    rows = decision.rows
    if rows.templates or rows.attachments:
        library = await restored_library(
            service,
            templates=rows.templates,
            declarations=rows.declarations,
            attachments=[(row, _template(decision, row.template)) for row in rows.attachments.values()],
        )
        await _compile_templates(decision, library)
        await _check_attachments(service, decision, library)
    await _close_compositions(service, decision)
    return decision


def _held_render(ownership: StateTemplateOwnership) -> ProgramRender:
    """The render of a template's own bodies, with the right of its owner."""
    manager = tai42_app.storage.resource_manager
    holder = held_by(ownership.owner)
    return lambda text: manager.render_held_text(text, holder)


async def _compile_programs(row: TemplateRow) -> None:
    """Compile ``row``'s ``template_jq`` programs as its rendered texts, and its bodies that read no stored text."""
    plain = {
        name: program.model_copy(update={"jq": TemplatedText(content=row.programs[name])})
        for name, program in (row.doc.template_jq or {}).items()
    }
    texts = {id(program.jq): row.programs[name] for name, program in plain.items()}
    render = _held_render(row.ownership)

    async def rendered(text: TemplatedText) -> str:
        return texts[id(text)] if id(text) in texts else await render(text)

    await compile_programs_reading_no_stored_text(row.doc.model_copy(update={"template_jq": plain}), rendered)


async def _read_templates(
    service: StatesService, payload: dict[str, Any], decision: _Decision, *, overwrite: bool
) -> None:
    """Every template row, kept or to write; the programs of one to write are still to be compiled."""
    for entry in payload.get("templates") or []:
        name = entry.get("name") if isinstance(entry, dict) else None
        try:
            row = template_row(payload, entry)
            await assert_templates_recorded(state_template_template_refs(row.doc), TemplateValidationError)
            validate_template_document(row.body)
            if isinstance(row.doc.schema_, dict):
                validate_template_fragment(row.doc, row.doc.schema_)
        except _ROW_ERRORS as exc:
            decision.refused.templates[str(name)] = str(exc)
            continue
        name = row.doc.name
        decision.archived_ids[name] = row.id
        held = await service._store.get_template(name)
        stored = None if held is None else TemplateRow.stored(held)
        if stored is not None and stored.doc != row.doc:
            decision.differing_templates[name] = stored.id
        if stored is not None and not overwrite:
            decision.kept.templates[name] = stored
        else:
            decision.rows.templates[name] = row


async def _compile_templates(decision: _Decision, library: JqLibrary) -> None:
    """Refuse each template to write whose programs do not compile in its owner's view of ``library``."""
    for name, row in list(decision.rows.templates.items()):
        try:
            with pinned(view_for(library, row.ownership.owner)):
                await _compile_programs(row)
        except _ROW_ERRORS as exc:
            del decision.rows.templates[name]
            decision.refused.templates[name] = str(exc)


async def _check_declarations(
    service: StatesService, payload: dict[str, Any], decision: _Decision, *, overwrite: bool
) -> None:
    for entry in payload.get("declarations") or []:
        name = entry.get("name") if isinstance(entry, dict) else None
        try:
            row = declaration_row(entry)
            decl = row.doc
            validate_schema(row.effective)
            if isinstance(decl.schema_, dict):
                validate_schema(decl.schema_)
            await assert_templates_recorded(declaration_template_refs(decl), ValueError)
            stored = await service._store.get_declaration(decl.name)
            held = None if overwrite else stored
            if held is None:
                await _check_records_rules(service, decl, row.effective, stored)
        except _ROW_ERRORS as exc:
            decision.refused.declarations[str(name)] = str(exc)
            continue
        if held is not None:
            decision.kept.declarations.add(decl.name)
        else:
            decision.rows.declarations[decl.name] = row


async def _check_records_rules(
    service: StatesService, decl: StateDeclaration, effective: dict[str, Any], existing: dict[str, Any] | None
) -> None:
    """The schema change's rules over the stored and restored effective schemas; no held save may stand."""
    if existing is None:
        return
    store = service._store
    deadline = monotonic() + states_settings().outbox_drain_timeout_seconds
    await drain_state(service, decl.name, deadline, held="raise", scan="restore")
    _total, _per_field, per_kind = await store.field_stats(decl.name)
    decide = change_decision(
        _restore_change(decl, effective), [], migrating=False, creates=True, check=removed_kinds_check(decl, [])
    )
    async with aclosing(_stored_records(service, decl.name)) as records:
        await decide(existing, per_kind, HeldUnderLock(saves=[], records=[], uncounted=[]), records)


def _restore_change(decl: StateDeclaration, effective: dict[str, Any]) -> SchemaChange:
    """The change of ``decl``'s effective schema to ``effective``, the backup's composition, a restore makes."""
    return SchemaChange(state=decl.name, effective_schema=effective, act="restore", migratable=False)


async def _stored_records(service: StatesService, state: str) -> AsyncGenerator[dict[str, Any]]:
    """Every stored record of ``state``, on a transaction opened at the first read; rules that read none open none."""
    store = service._store
    async with store.begin() as conn, aclosing(store.stream_state_records(conn, state)) as records:
        async for record in records:
            yield record


def _template(decision: _Decision, name: str) -> TemplateRow:
    """The template ``name`` the restore leaves: the one it writes, else the one it keeps; ``ValueError`` for none."""
    row = decision.rows.templates.get(name) or decision.kept.templates.get(name)
    if row is None:
        raise ValueError(f"its template {name!r} is not restored with it")
    return row


async def _read_attachments(service: StatesService, payload: dict[str, Any], decision: _Decision) -> None:
    """Every attachment row, kept or to write; the values of one to write are still to be checked."""
    for entry in payload.get("attachments") or []:
        key = (str(entry.get("state")), str(entry.get("template"))) if isinstance(entry, dict) else ("?", "?")
        try:
            row = attachment_row(entry)
            if row.state in decision.kept.declarations:
                if await service._store.get_attachment(row.state, row.template) is None:
                    raise ValueError(f"its state {row.state!r} is kept as stored without it")
                decision.kept.attachments.add(key)
                continue
            if row.state not in decision.rows.declarations:
                raise ValueError(f"its state {row.state!r} is not restored with it")
            _template(decision, row.template)
        except _ROW_ERRORS as exc:
            decision.refused.attachments[key] = str(exc)
            continue
        decision.rows.attachments[key] = row


async def _check_attachments(service: StatesService, decision: _Decision, library: JqLibrary) -> None:
    """Refuse each attachment to write whose values break its template's rules or a registered validator's."""
    for key, row in list(decision.rows.attachments.items()):
        try:
            template = _template(decision, row.template)
            await _check_values(row, template, library)
            effective = decision.rows.declarations[row.state].effective
            await service._run_attach_validators(row.state, row.path, template.doc, row.declarations, effective)
        except _ROW_ERRORS as exc:
            del decision.rows.attachments[key]
            decision.refused.attachments[key] = str(exc)


async def _check_values(row: AttachmentRow, template: TemplateRow, library: JqLibrary) -> None:
    """``row``'s values against ``template``, whose check runs in its owner's view of ``library``."""
    doc = template.doc
    parameters = effective_parameters(doc, row.parameters)
    validate_effective_parameters(doc, parameters)
    validate_attach_declarations_schema(doc, row.declarations)
    check = doc.declarations.check if doc.declarations is not None else None
    if check is not None and reads_stored_text(check):
        await assert_templates_recorded(_check_refs(check), TemplateValidationError)
        return
    with pinned(view_for(library, template.ownership.owner)):
        await evaluate_declarations_check(doc, row.declarations, parameters, _held_render(template.ownership))


def _check_refs(check: TemplatedText) -> list[TemplateRef]:
    return [TemplateRef(id=resource_id, site="declarations.check") for resource_id in stored_ids_named(check)]


async def _close_compositions(service: StatesService, decision: _Decision) -> None:
    """Refuse every row whose composition a refused, missing or differently kept row enters, to a fixpoint."""
    rows, refused = decision.rows, decision.refused
    target_attached: dict[str, set[str]] = {
        state: {row["template"] for row in await service._store.list_attachments_for_state(state)}
        for state in rows.declarations
    }
    changed_templates: dict[str, set[str]] = {
        name: {row["state"] for row in await service._store.list_attachments_to_record(record_id)}
        for name, record_id in decision.differing_templates.items()
        if name in rows.templates
    }
    kept_differing = {name for name in decision.kept.templates if name in decision.differing_templates}
    while (
        _refuse_incomplete_states(rows, refused, target_attached)
        | _refuse_changed_templates(rows, refused, changed_templates)
        | _refuse_orphaned_attachments(rows, refused, decision.kept, kept_differing)
    ):
        pass


def _refuse_incomplete_states(rows: _Rows, refused: _Refusals, target_attached: dict[str, set[str]]) -> bool:
    """Refuse each state whose target attachments the payload lacks or whose payload attachment fell."""
    moved = False
    for state in list(rows.declarations):
        missing = sorted(target_attached[state] - {t for s, t in rows.attachments if s == state})
        fallen = sorted(t for (s, t) in refused.attachments if s == state)
        if missing:
            reason = f"the target attaches {missing[0]!r} on it, which the backup does not restore"
        elif fallen:
            reason = f"its attachment of {fallen[0]!r} is refused"
        else:
            continue
        del rows.declarations[state]
        refused.declarations[state] = reason
        moved = True
    return moved


def _refuse_changed_templates(rows: _Rows, refused: _Refusals, changed: dict[str, set[str]]) -> bool:
    """Refuse each template whose body changes while a target state attaching it does not land."""
    moved = False
    for name in list(rows.templates):
        outside = sorted(s for s in changed.get(name, set()) if s not in rows.declarations)
        if not outside:
            continue
        del rows.templates[name]
        refused.templates[name] = f"its body changes and the target state {outside[0]!r} attaching it is not restored"
        moved = True
    return moved


def _refuse_orphaned_attachments(rows: _Rows, refused: _Refusals, kept: _Kept, kept_differing: set[str]) -> bool:
    """Refuse each attachment whose state or template is refused, or whose template is kept with another body."""
    moved = False
    for key in list(rows.attachments):
        state, template = key
        if state not in rows.declarations:
            reason = f"its state {state!r} is refused"
        elif template in kept_differing:
            reason = f"its template {template!r} is kept with a body differing from the backup's"
        elif template not in rows.templates and template not in kept.templates:
            reason = f"its template {template!r} is refused"
        else:
            continue
        del rows.attachments[key]
        refused.attachments[key] = reason
        moved = True
    return moved


async def _existing(service: StatesService, rows: _Rows) -> dict[str, set[Any]]:
    """Which surviving rows the target already holds, for the created/updated tally."""
    return {
        "templates": {n for n in rows.templates if await service._store.get_template(n) is not None},
        "declarations": {n for n in rows.declarations if await service._store.get_declaration(n) is not None},
        "attachments": {k for k in rows.attachments if await service._store.get_attachment(*k) is not None},
    }


async def _write(service: StatesService, decision: _Decision) -> None:
    """Write the surviving rows in one transaction under the declaration locks; no render, no composition.

    Each state's declaration row and its attachment rows are the row write of one guarded schema change to the
    backup's effective schema.
    """
    rows = decision.rows
    if not (rows.templates or rows.declarations or rows.attachments):
        return
    store = service._store
    async with store.attached_template_write(rows.templates, declarations=rows.declarations) as conn:
        for name, row in sorted(rows.templates.items()):
            await store.upsert_template(
                name,
                row.body,
                None,
                programs=row.programs,
                jq_source=row.jq_source,
                ownership=row.ownership,
                conn=conn,
            )
        made_to = await _made_to(service, decision, conn)
        for _name, declaration in sorted(rows.declarations.items()):
            await service.apply_schema_change(
                _restore_change(declaration.doc, declaration.effective),
                write_row=partial(_write_state_rows, service, rows, made_to, declaration),
                held_saves=[],
                creates=True,
                check=removed_kinds_check(declaration.doc, []),
                conn=conn,
            )


async def _made_to(
    service: StatesService, decision: _Decision, conn: AsyncConnection[Any]
) -> dict[_AttachmentKey, str]:
    """The template record each attachment to write is made to, the templates already written on ``conn``."""
    attachments = decision.rows.attachments
    standing = await service._store.template_ids({row.template for row in attachments.values()}, conn=conn)
    return {
        key: standing[row.template] if row.template_id == decision.archived_ids[row.template] else row.template_id
        for key, row in attachments.items()
    }


async def _write_state_rows(
    service: StatesService,
    rows: _Rows,
    made_to: dict[_AttachmentKey, str],
    declaration: DeclarationRow,
    conn: AsyncConnection[Any],
) -> None:
    """Write the ``declaration`` row and every surviving attachment row on its state, on ``conn``."""
    store = service._store
    decl = declaration.doc
    await store.upsert_declaration_row(
        decl.name,
        decl.description,
        decl.schema_.model_dump() if isinstance(decl.schema_, TemplatedText) else decl.schema_,
        decl.subject_kinds,
        decl.default_subject_kind,
        decl.retention_days,
        effective_schema=declaration.effective,
        ownership=declaration.ownership,
        conn=conn,
    )
    for key, row in sorted(rows.attachments.items()):
        if row.state == decl.name:
            await store.upsert_attachment(
                row.state,
                row.template,
                row.path,
                row.parameters,
                row.declarations,
                template_id=made_to[key],
                conn=conn,
            )


def _tally(report: dict[str, Any], decision: _Decision, existed: dict[str, set[Any]]) -> None:
    rows, kept, refused = decision.rows, decision.kept, decision.refused
    report["templates"]["skipped_existing"] += len(kept.templates)
    report["declarations"]["skipped_existing"] += len(kept.declarations)
    report["attachments"]["skipped_existing"] += len(kept.attachments)
    for name in rows.templates:
        report["templates"]["updated" if name in existed["templates"] else "created"] += 1
    for name in rows.declarations:
        report["declarations"]["updated" if name in existed["declarations"] else "created"] += 1
    for key in rows.attachments:
        report["attachments"]["updated" if key in existed["attachments"] else "created"] += 1
    for name, reason in refused.templates.items():
        report["templates"]["failed"] += 1
        report["errors"].append(f"template {name!r}: {reason}")
    for name, reason in refused.declarations.items():
        report["declarations"]["failed"] += 1
        report["errors"].append(f"declaration {name!r}: {reason}")
    for (state, template), reason in refused.attachments.items():
        report["attachments"]["failed"] += 1
        report["errors"].append(f"attachment {state!r} ← {template!r}: {reason}")


__all__ = ["restore_configuration"]
