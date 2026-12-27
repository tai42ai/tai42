"""The states section's restore of its configuration rows: templates, declarations and attachments.

A restore writes the rows as the backup holds them, the declarations' composed ``effective_schema``
among them, and renders no stored text a body names or includes: a restore is no principal's use of
one. It proves every rule that needs no such render — each row's shape, each stored id a recorded
stored file, a template's document checks (and its fragment's where the fragment is inline) and its
program bodies that read no stored text, rendered and compiled against the jq library as the restore
left it, a declaration's effective and inline base schemas, the records rules over the stored and
restored effective schemas, an attachment's values against its template document and the registered
attach validators — and composes nothing; the composition is the live doors'. A body that reads a
stored text is rendered and compiled where it runs, as its user. The bodies it compiles compose with
the jq library as every compile does; a refusal that compile meets at a text out of the restorer's
reach is judged at use, so no row is lost to the restorer's reach.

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
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Collection, Iterable
from contextlib import aclosing
from dataclasses import dataclass, field
from functools import partial
from time import monotonic
from typing import TYPE_CHECKING, Any

from psycopg import AsyncConnection
from pydantic import BaseModel, ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.states.errors import StatesError, TemplateValidationError
from tai42_contract.states.models import StateDeclaration, StateTemplateDocument
from tai42_contract.template import TemplatedText
from tai42_contract.tools import TemplateRef
from tai42_kit.model_refusals import refusals_text
from tai42_kit.states.schema_change_rules import SchemaChange
from tai42_kit.states.schema_rules import validate_schema
from tai42_kit.states.template_refs import declaration_template_refs, state_template_template_refs
from tai42_kit.states.templates.attach_rules import (
    effective_parameters,
    evaluate_declarations_check,
    validate_attach_declarations_schema,
    validate_attach_path,
    validate_effective_parameters,
)
from tai42_kit.states.templates.programs import ProgramRender, compile_programs_reading_no_stored_text
from tai42_kit.states.templates.validate import validate_template_document, validate_template_fragment
from tai42_kit.template.stored_names import reads_stored_text, stored_ids_named

from tai42_skeleton.states.db import states_settings
from tai42_skeleton.states.outbox.drain import drain_state
from tai42_skeleton.states.service.declarations import removed_kinds_check
from tai42_skeleton.states.service.schema_change import change_decision
from tai42_skeleton.states.store.held_saves import HeldUnderLock
from tai42_skeleton.storage.references import assert_templates_recorded
from tai42_skeleton.template.out_of_reach import judged_at_use

if TYPE_CHECKING:
    from tai42_skeleton.states.service import StatesService

# What a malformed or refused row raises: the state store's own error family plus the shape errors
# a hand-edited payload produces.
_ROW_ERRORS = (StatesError, KeyError, TypeError, ValueError)

type _AttachmentKey = tuple[str, str]


@dataclass
class _Rows:
    """The payload's configuration rows that passed their own checks, by key."""

    templates: dict[str, tuple[StateTemplateDocument, dict[str, Any]]] = field(default_factory=dict)
    declarations: dict[str, tuple[StateDeclaration, dict[str, Any]]] = field(default_factory=dict)
    attachments: dict[_AttachmentKey, dict[str, Any]] = field(default_factory=dict)


@dataclass
class _Kept:
    """The payload rows the ``skip`` mode leaves as the target stores them."""

    templates: dict[str, StateTemplateDocument] = field(default_factory=dict)
    """Each kept template's stored document, by name."""
    declarations: dict[str, dict[str, Any]] = field(default_factory=dict)
    """Each kept state's stored effective schema, by name."""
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
    differing_templates: set[str] = field(default_factory=set)
    """The payload templates the target holds whose stored document differs from the payload's."""


async def restore_configuration(
    service: StatesService, payload: dict[str, Any], report: dict[str, Any], *, overwrite: bool
) -> None:
    """Restore the payload's template, declaration and attachment rows onto ``service``'s store, tallying ``report``.

    ``report`` is the section's per-entity tally (``templates`` / ``declarations`` / ``attachments``
    with ``created`` / ``updated`` / ``skipped_existing`` / ``failed``) and its ``errors`` list;
    ``overwrite`` is the import mode. The attachments lock is held over the checks and the write, so
    no door binding saved meanwhile meets an attachment its own checks never read.
    """
    service._ensure_available()
    async with service.attachments_lock():
        decision = await _decide(service, payload, overwrite=overwrite, stored_with_it=())
        existed = await _existing(service, decision.rows)
        await _write(service, decision)
    _tally(report, decision, existed)


async def restored_templates(
    service: StatesService, payload: dict[str, Any], *, overwrite: bool, stored_with_it: Collection[str]
) -> dict[str, StateTemplateDocument]:
    """The template documents :func:`restore_configuration` of ``payload`` writes, by name; nothing is written.

    The restore's own decision, under the attachments lock as the restore takes it, made before the import's
    earlier sections land: an id in ``stored_with_it``, a stored file one of them writes, counts as recorded.
    """
    service._ensure_available()
    async with service.attachments_lock():
        decision = await _decide(service, payload, overwrite=overwrite, stored_with_it=stored_with_it)
    return {name: doc for name, (doc, _entry) in decision.rows.templates.items()}


async def _decide(
    service: StatesService, payload: dict[str, Any], *, overwrite: bool, stored_with_it: Collection[str]
) -> _Decision:
    """Every row's checks, the ``skip`` mode's kept rows and the composition closure; nothing is written."""
    decision = _Decision()
    await _check_templates(service, payload, decision, overwrite=overwrite, stored_with_it=stored_with_it)
    await _check_declarations(service, payload, decision, overwrite=overwrite, stored_with_it=stored_with_it)
    await _check_attachments(service, payload, decision, stored_with_it=stored_with_it)
    await _close_compositions(service, decision)
    return decision


def _validated_row[M: BaseModel](model: type[M], row: dict[str, Any]) -> M:
    """``row`` validated as ``model``; a refused row raises ``ValueError`` naming each refusal, quoting no value."""
    try:
        return model.model_validate(row)
    except ValidationError as exc:
        raise ValueError(refusals_text(model, exc)) from exc


async def _compile_judged_programs(doc: StateTemplateDocument, render: ProgramRender) -> None:
    """Compile ``doc``'s program bodies that read no stored text; a refusal judged at use is not the row's."""
    try:
        await compile_programs_reading_no_stored_text(doc, render)
    except TemplateValidationError as exc:
        if not judged_at_use(exc):
            raise


async def _assert_recorded(
    refs: Iterable[TemplateRef], error: Callable[[str], Exception], stored_with_it: Collection[str]
) -> None:
    """Raise ``error`` where a reference names no recorded stored file and none the same import writes."""
    await assert_templates_recorded([ref for ref in refs if ref.id not in stored_with_it], error)


async def _check_templates(
    service: StatesService,
    payload: dict[str, Any],
    decision: _Decision,
    *,
    overwrite: bool,
    stored_with_it: Collection[str],
) -> None:
    render = tai42_app.storage.resource_manager.render_templated_text
    for entry in payload.get("templates") or []:
        name = entry.get("name") if isinstance(entry, dict) else None
        try:
            if not isinstance(entry, dict):
                raise TypeError(f"template row must be an object, got {type(entry).__name__}")
            doc = _validated_row(StateTemplateDocument, entry)
            await _assert_recorded(state_template_template_refs(doc), TemplateValidationError, stored_with_it)
            validate_template_document(entry)
            if isinstance(doc.schema_, dict):
                validate_template_fragment(doc, doc.schema_)
            await _compile_judged_programs(doc, render)
        except _ROW_ERRORS as exc:
            decision.refused.templates[str(name)] = str(exc)
            continue
        held = await service._store.get_template(doc.name)
        stored = None if held is None else StateTemplateDocument.model_validate(held["body"])
        if stored is not None and stored != doc:
            decision.differing_templates.add(doc.name)
        if stored is not None and not overwrite:
            decision.kept.templates[doc.name] = stored
        else:
            decision.rows.templates[doc.name] = (doc, entry)


async def _check_declarations(
    service: StatesService,
    payload: dict[str, Any],
    decision: _Decision,
    *,
    overwrite: bool,
    stored_with_it: Collection[str],
) -> None:
    for entry in payload.get("declarations") or []:
        name = entry.get("name") if isinstance(entry, dict) else None
        try:
            if not isinstance(entry, dict):
                raise TypeError(f"declaration row must be an object, got {type(entry).__name__}")
            effective = entry.get("effective_schema")
            if not isinstance(effective, dict):
                raise TypeError("the declaration row carries no effective_schema object")
            decl = _validated_row(StateDeclaration, {k: v for k, v in entry.items() if k != "effective_schema"})
            validate_schema(effective)
            if isinstance(decl.schema_, dict):
                validate_schema(decl.schema_)
            await _assert_recorded(declaration_template_refs(decl), ValueError, stored_with_it)
            stored = await service._store.get_declaration(decl.name)
            held = None if overwrite else stored
            if held is None:
                await _check_records_rules(service, decl, effective, stored)
        except _ROW_ERRORS as exc:
            decision.refused.declarations[str(name)] = str(exc)
            continue
        if held is not None:
            decision.kept.declarations[decl.name] = held["effective_schema"]
        else:
            decision.rows.declarations[decl.name] = (decl, effective)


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


def _template_document(decision: _Decision, name: str) -> StateTemplateDocument | None:
    """The document the restore leaves for template ``name``: the one it writes, else the one it keeps."""
    if name in decision.rows.templates:
        return decision.rows.templates[name][0]
    return decision.kept.templates.get(name)


def _effective_schema(decision: _Decision, state: str) -> dict[str, Any] | None:
    """The effective schema the restore leaves for ``state``: the one it writes, else the one it keeps."""
    if state in decision.rows.declarations:
        return decision.rows.declarations[state][1]
    return decision.kept.declarations.get(state)


async def _check_attachments(
    service: StatesService, payload: dict[str, Any], decision: _Decision, *, stored_with_it: Collection[str]
) -> None:
    render = tai42_app.storage.resource_manager.render_templated_text
    for entry in payload.get("attachments") or []:
        key = (str(entry.get("state")), str(entry.get("template"))) if isinstance(entry, dict) else ("?", "?")
        try:
            if not isinstance(entry, dict):
                raise TypeError(f"attachment row must be an object, got {type(entry).__name__}")
            state, template = entry["state"], entry["template"]
            if state in decision.kept.declarations:
                if await service._store.get_attachment(state, template) is None:
                    raise ValueError(f"its state {state!r} is kept as stored without it")
                decision.kept.attachments.add(key)
                continue
            effective = _effective_schema(decision, state)
            if effective is None:
                raise ValueError(f"its state {state!r} is not restored with it")
            doc = _template_document(decision, template)
            if doc is None:
                raise ValueError(f"its template {template!r} is not restored with it")
            validate_attach_path(entry.get("path") or [])
            declarations = dict(entry.get("declarations") or {})
            parameters = effective_parameters(doc, dict(entry.get("parameters") or {}))
            validate_effective_parameters(doc, parameters)
            validate_attach_declarations_schema(doc, declarations)
            check = doc.declarations.check if doc.declarations is not None else None
            if check is not None and reads_stored_text(check):
                await _assert_recorded(_check_refs(check), TemplateValidationError, stored_with_it)
            else:
                await evaluate_declarations_check(doc, declarations, parameters, render)
            await service._run_attach_validators(state, list(entry.get("path") or []), doc, declarations, effective)
        except _ROW_ERRORS as exc:
            decision.refused.attachments[key] = str(exc)
            continue
        decision.rows.attachments[key] = entry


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
        name: {row["state"] for row in await service._store.list_attachments_of_template(name)}
        for name in rows.templates
        if name in decision.differing_templates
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
    async with store.begin() as conn:
        await store.lock_declarations(sorted(rows.declarations), conn=conn)
        for name, (_doc, entry) in sorted(rows.templates.items()):
            await store.upsert_template(name, entry, None, conn=conn)
        for _name, (decl, effective) in sorted(rows.declarations.items()):
            await service.apply_schema_change(
                _restore_change(decl, effective),
                write_row=partial(_write_state_rows, service, decision, decl, effective),
                held_saves=[],
                creates=True,
                check=removed_kinds_check(decl, []),
                conn=conn,
            )


async def _write_state_rows(
    service: StatesService,
    decision: _Decision,
    decl: StateDeclaration,
    effective: dict[str, Any],
    conn: AsyncConnection[Any],
) -> None:
    """Write ``decl``'s declaration row and every surviving attachment row on its state, on ``conn``."""
    store = service._store
    await store.upsert_declaration_row(
        decl.name,
        decl.description,
        decl.schema_.model_dump() if isinstance(decl.schema_, TemplatedText) else decl.schema_,
        decl.subject_kinds,
        decl.default_subject_kind,
        decl.retention_days,
        effective_schema=effective,
        conn=conn,
    )
    rows = decision.rows
    for (state, template), entry in sorted(rows.attachments.items()):
        if state != decl.name:
            continue
        doc = rows.templates[template][0] if template in rows.templates else decision.kept.templates[template]
        await store.upsert_attachment(
            state,
            template,
            list(entry.get("path") or []),
            effective_parameters(doc, dict(entry.get("parameters") or {})),
            dict(entry.get("declarations") or {}),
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


__all__ = ["restore_configuration", "restored_templates"]
