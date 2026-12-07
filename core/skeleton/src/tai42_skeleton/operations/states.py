"""Operations for the subject-keyed state store and its sibling template and retention doors.

Covers ``/api/states*``, ``/api/state-templates*`` and ``/api/state-retention/prune``.
Thin, request-free operations over the ``tai42_app.states`` facet (the HTTP routes in
:mod:`tai42_skeleton.routers.states` are their adapters). Every operation runs its facet
call inside :func:`_states_door`, which maps the store's typed errors
(:mod:`tai42_contract.states.errors`) to the operation error the adapter answers with —
501 not-configured, 404 not-found, 409 exists/in-use/conflict, 422 schema/subject/regime/
path/value, 412 narrowing-needs-confirmation — so one mapping governs every door.

A write door supplies an empty :class:`~tai42_contract.states.WriteOrigin`: the platform
write chokepoint completes it from the state context the request's route deposited (its
door's name and the request principal), so the audit ledger records who wrote through the
API without the door forging provenance.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from pydantic import ValidationError
from tai42_contract.errors import UnavailableError
from tai42_contract.states import (
    ApplyResult,
    AttachBody,
    RecordCheckPage,
    RecordValidation,
    StateDeclaration,
    StateRecord,
    StateSubject,
    StateTemplateDocument,
    TemplateJqApplyResult,
    TemplateJqResult,
    WriteOrigin,
    WritesPage,
)
from tai42_contract.states.errors import (
    AttachConflictError,
    DeclarationInUseError,
    DeferredCallRefusedError,
    InvalidPathError,
    NonAdditiveRedeclareError,
    RegimeViolationError,
    SchemaValidationError,
    StateExistsError,
    StateNotFoundError,
    StatePendingSaveFailedError,
    StatePendingSaveTimeoutError,
    StatesError,
    StatesNotConfiguredError,
    SubjectFoldError,
    SubjectRefusedError,
    TemplateExistsError,
    TemplateInUseError,
    TemplateValidationError,
    ValueValidationError,
)

from tai42_skeleton.app import instance
from tai42_skeleton.operations import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    NotSupportedError,
    ValidationRejectedError,
    operation,
)
from tai42_skeleton.operations._paging import cursor_refusal, page_limit
from tai42_skeleton.operations.adapter import refusals_text
from tai42_skeleton.operations.holders import detach_holders, holders_preview, holders_refusal
from tai42_skeleton.operations.response_models.holders import HoldersPreview
from tai42_skeleton.operations.response_models.states import (
    AttachAck,
    AttachUpdateAck,
    DetachAck,
    EraseAck,
    FoldReport,
    PruneResult,
    ServedStateView,
    StateAttachmentList,
    StateAttachmentRow,
    StateConsumerList,
    StateDeclarationList,
    StateDeclarationPutResponse,
    StateDeleteResult,
    StateRecordOrNull,
    StateSearchPage,
    StateStats,
    StateSubjectsPage,
    StateTemplateCatalog,
)
from tai42_skeleton.states.service.records import FoldMode

# The machine-readable code the states OFF refusal carries; the message is the store's own.
_NOT_CONFIGURED_CODE = "states-not-configured"

#: The largest page a paged states door serves. A larger ``page_size`` is capped to it, never refused.
MAX_STATES_PAGE_SIZE = 500

# The store's typed errors → the operation error (hence HTTP status) the door answers.
# StatesNotConfiguredError is handled first (it carries the stable OFF code); every other
# class maps by exact type, so a new error class added upstream fails LOUDLY as a 500
# rather than being silently mis-mapped.
_ERROR_MAP: dict[type[StatesError], type] = {
    StateNotFoundError: NotFoundError,
    StateExistsError: ConflictError,
    NonAdditiveRedeclareError: ConflictError,
    DeclarationInUseError: ConflictError,
    SubjectFoldError: ConflictError,
    TemplateExistsError: ConflictError,
    TemplateInUseError: ConflictError,
    AttachConflictError: ConflictError,
    SubjectRefusedError: ValidationRejectedError,
    SchemaValidationError: ValidationRejectedError,
    InvalidPathError: ValidationRejectedError,
    ValueValidationError: ValidationRejectedError,
    RegimeViolationError: ValidationRejectedError,
    TemplateValidationError: ValidationRejectedError,
    StatePendingSaveFailedError: ConflictError,
    StatePendingSaveTimeoutError: UnavailableError,
    DeferredCallRefusedError: ValidationRejectedError,
}


@contextmanager
def _states_door() -> Iterator[None]:
    """Translate the store's typed errors into the operation error the adapter maps to a status.

    The one seam every states operation runs its facet call through.
    """
    try:
        with cursor_refusal():
            yield
    except StatesNotConfiguredError as exc:
        raise NotSupportedError(str(exc), extra={"code": _NOT_CONFIGURED_CODE}) from exc
    except StatesError as exc:
        mapped = _ERROR_MAP.get(type(exc))
        if mapped is None:
            raise
        # A structured payload the raiser attached (e.g. a reconcile refusal's orphan list)
        # rides onto the operation error body so a UI keys its follow-up on the data.
        raise mapped(str(exc), extra=exc.extra) from exc


def _states():
    return instance.app.states


def _subject(target_kind: str, target_name: str, kind: str, key: str) -> StateSubject:
    """Build a :class:`StateSubject` from the record route's path segments.

    A malformed segment (a bad target kind, an over-long key) is a 422 rejected input.
    """
    try:
        return StateSubject.model_validate(
            {"target_kind": target_kind, "target_name": target_name, "kind": kind, "key": key}
        )
    except ValidationError as exc:
        raise ValidationRejectedError(f"invalid subject: {refusals_text(StateSubject, exc)}") from exc


# --------------------------------------------------------------------------- #
# Declarations                                                                 #
# --------------------------------------------------------------------------- #
@operation(
    summary="List declared states",
    tags=["states"],
    errors=[NotSupportedError],
    response_model=StateDeclarationList,
)
async def list_states() -> list[dict[str, Any]]:
    """Every declared state, base + composed effective schema included, each with its ``updated_at``.

    The ``updated_at`` timestamp is the Updated column.
    """
    with _states_door():
        # ``mode="json"`` so the served ``updated_at`` datetime encodes as an ISO string;
        # a python-mode dump leaves a raw datetime the JSON response cannot serialize.
        return [decl.model_dump(mode="json") for decl in await _states().list_declarations()]


@operation(
    summary="Get a state",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError],
    response_model=ServedStateView,
)
async def get_state(name: str) -> dict[str, Any]:
    """One state's served declaration.

    Base ``schema``, ``effective_schema``, ``subject_kinds``, ``default_subject_kind``, its
    ``attachments``, computed ``regimes`` and ``updated_at`` (the ISO timestamp of its last
    write).
    """
    with _states_door():
        return await _states().served_declaration(name)


@operation(
    summary="Create or re-declare a state",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, ValidationRejectedError, ConflictError, NotFoundError, UnavailableError],
    response_model=StateDeclarationPutResponse,
)
async def put_state(name: str, declaration: dict[str, Any]) -> dict[str, Any]:
    """Upsert a state declaration; the ``name`` is taken from the path.

    With records present only additive schema changes are accepted — a narrowing is refused
    while records exist. The state's pending saves are applied first; a save held by a failed
    save counts as records present and an accepted re-declare names it in ``held``.
    """
    body = {**declaration, "name": name}
    try:
        decl = StateDeclaration.model_validate(body)
    except ValidationError as exc:
        raise ValidationRejectedError(f"invalid declaration: {refusals_text(StateDeclaration, exc)}") from exc
    with _states_door():
        try:
            saved = await _states().put_declaration(decl)
        except ValueError as exc:
            # ``effective_schema`` supplied by a client (computed by the platform) is a
            # rejected input, not a store fault.
            raise ValidationRejectedError(str(exc)) from exc
    return {**saved.declaration.model_dump(mode="json"), "held": [h.model_dump(mode="json") for h in saved.held]}


@operation(
    summary="Delete a state",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ConflictError, UnavailableError],
    response_model=StateDeleteResult,
)
async def delete_state(name: str) -> dict[str, Any]:
    """Delete a state with its records, attachments and aliases; refused while a consumer binds it."""
    with _states_door():
        await _states().delete_declaration(name)
    return {"deleted": True, "name": name}


@operation(
    summary="A state's record statistics",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError, UnavailableError],
    response_model=StateStats,
)
async def state_stats(name: str) -> dict[str, Any]:
    """Record counts for a state — the total and the per-subject-kind breakdown."""
    with _states_door():
        return await _states().stats(name)


# --------------------------------------------------------------------------- #
# Attachments                                                                  #
# --------------------------------------------------------------------------- #
@operation(
    summary="List a state's attachments",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError],
    response_model=StateAttachmentList,
)
async def list_state_attachments(name: str) -> list[dict[str, Any]]:
    """Every template attached on the state — its path, resolved parameters and declarations."""
    with _states_door():
        return await _states().list_attachments(name)


@operation(
    summary="Get a state's attachment",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError],
    response_model=StateAttachmentRow,
)
async def get_state_attachment(name: str, template: str) -> dict[str, Any]:
    """One template's attachment on the state — its path, resolved parameters and declarations.

    The same row the list serves. A template not attached on the state is a 404.
    """
    with _states_door():
        rows = await _states().list_attachments(name, template=template)
    if not rows:
        raise NotFoundError(f"template {template!r} is not attached on state {name!r}")
    return rows[0]


@operation(
    summary="Attach a template on a state",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError],
    response_model=AttachAck,
)
async def attach_state_template(name: str, template: str, body: dict[str, Any]) -> dict[str, Any]:
    """Attach ``template`` on the state at the body's ``path`` with its parameters and static declarations.

    Recomposes and validates the effective schema in one transaction.
    """
    try:
        attach_body = AttachBody.model_validate(body)
    except ValidationError as exc:
        raise ValidationRejectedError(f"invalid attach body: {refusals_text(AttachBody, exc)}") from exc
    with _states_door():
        held = await _states().attach(name, template, attach_body)
    return {"attached": True, "state": name, "template": template, "held": [h.model_dump(mode="json") for h in held]}


@operation(
    summary="Update an attachment's declarations",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError],
    response_model=AttachUpdateAck,
)
async def update_state_attachment(
    name: str, template: str, declarations: dict[str, Any], options: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Replace an attachment's static declaration values and reconcile ``options``.

    Re-runs the attach validators and reconcilers and recomposes the effective schema.
    """
    with _states_door():
        held = await _states().update_attachment_declarations(name, template, declarations, options=options)
    return {"updated": True, "state": name, "template": template, "held": [h.model_dump(mode="json") for h in held]}


async def _require_attachment(name: str, template: str) -> None:
    """Raise the 404 for a template not attached on ``name`` (an unknown state attaches none)."""
    with _states_door():
        attached = await _states().list_attachments(name, template=template)
    if not attached:
        raise NotFoundError(f"template {template!r} is not attached on state {name!r}")


@operation(
    summary="List live holders of a state's template attachment",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError],
    response_model=HoldersPreview,
)
async def state_template_referees(name: str, template: str) -> dict[str, Any]:
    """Every live door binding a detach of ``template`` from ``name`` would be refused on — the gate's own gather.

    404 for an unknown state or an unattached template; a referee raising propagates loudly,
    exactly as at the gate.
    """
    await _require_attachment(name, template)
    holders = await detach_holders(name, template)
    return await holders_preview("detach", holders)


@operation(
    summary="Detach a template from a state",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ConflictError, ValidationRejectedError],
    response_model=DetachAck,
)
async def detach_state_template(name: str, template: str) -> dict[str, Any]:
    """Remove a template's attachment and recompose the effective schema — nothing else.

    A template still named by a live door binding (a preset version, a conversation config, a
    hook, a schedule, a plugin's binding) is a 409 that detaches nothing and lists those
    holders, so a binding never faults at run time on a template detached out from under it.
    """
    await _require_attachment(name, template)
    holders = await detach_holders(name, template)
    if holders:
        raise await holders_refusal(
            f"template {template!r} on state {name!r} cannot be detached", holders, "change those bindings first"
        )
    with _states_door():
        await _states().detach(name, template)
    return {"detached": True, "state": name, "template": template}


# --------------------------------------------------------------------------- #
# Subjects + records                                                           #
# --------------------------------------------------------------------------- #
@operation(
    summary="List a state's subjects",
    tags=["states"],
    errors=[BadRequestError, NotSupportedError, NotFoundError, UnavailableError],
    response_model=StateSubjectsPage,
)
async def list_state_subjects(
    name: str, kind: str | None = None, page_size: int = 200, cursor: str | None = None
) -> dict[str, Any]:
    """A keyset page of the subjects holding a record for the state, optionally one ``kind``."""
    limit = page_limit(page_size, max_page_size=MAX_STATES_PAGE_SIZE)
    with _states_door():
        return await _states().list_subjects(name, kind=kind, limit=limit, cursor=cursor)


@operation(
    summary="Search a state's records",
    tags=["states"],
    errors=[BadRequestError, NotSupportedError, NotFoundError, UnavailableError],
    response_model=StateSearchPage,
)
async def search_state_records(
    name: str, filters: dict[str, Any], page_size: int = 200, cursor: str | None = None
) -> dict[str, Any]:
    """A keyset page of records whose document contains ``filters`` (a JSON containment match)."""
    limit = page_limit(page_size, max_page_size=MAX_STATES_PAGE_SIZE)
    with _states_door():
        return await _states().search(name, filters, limit=limit, cursor=cursor)


@operation(
    summary="Validate a candidate record against a state's schema",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError],
    response_model=RecordValidation,
)
async def validate_state_record(name: str, data: Any) -> dict[str, Any]:
    """Check a candidate document against the state's effective schema without storing it.

    The request body IS the document (any JSON). A document that does not fit is answered with a
    ``200`` body ``{fits: false, reasons: [...]}`` naming every misfit; a non-object body or an
    effective schema with a broken ``$ref`` is a ``422``, and an undeclared state a ``404``.
    """
    with _states_door():
        result = await _states().validate_record(name, data)
    return result.model_dump()


@operation(
    summary="Check a state's stored records against its schema",
    tags=["states"],
    errors=[BadRequestError, NotSupportedError, NotFoundError, UnavailableError],
    response_model=RecordCheckPage,
)
async def check_state_records(
    name: str, kind: str | None = None, page_size: int = 200, cursor: str | None = None
) -> dict[str, Any]:
    """A keyset page of the stored records that do NOT fit the state's current effective schema.

    ``checked`` reports how many records the page read; ``items`` are only the misfits, each with
    every reason. Pages like the subjects listing (optionally one ``kind``); ``held`` names the
    saves held by a failed pending save that the page skipped.
    """
    limit = page_limit(page_size, max_page_size=MAX_STATES_PAGE_SIZE)
    with _states_door():
        page = await _states().check_records(name, kind=kind, limit=limit, cursor=cursor)
    return page.model_dump(mode="json")


@operation(
    summary="Read a subject's record",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError],
    response_model=StateRecordOrNull,
)
async def read_state_record(
    name: str, target_kind: str, target_name: str, kind: str, key: str
) -> dict[str, Any] | None:
    """One subject's record, or ``null`` when none exists.

    An unknown ``person`` subject is a refusal, never an empty document. A subject ``key``
    that contains ``/`` (a thread key is a thread id) is percent-encoded as one path segment;
    this holds for every single-record door.
    """
    subject = _subject(target_kind, target_name, kind, key)
    with _states_door():
        view = await _states().read(name, subject)
    return None if view is None else view.model_dump()


@operation(
    summary="Evaluate an input-purpose template_jq program for a subject",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError],
    response_model=TemplateJqResult,
)
async def eval_state_template_jq(
    name: str,
    target_kind: str,
    target_name: str,
    kind: str,
    key: str,
    program: str,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """An ``input``-purpose ``template_jq`` program's result for one subject — its jq over the record.

    ``params`` supplies the program's declared parameters. ``program`` may be unqualified or
    ``<template>.<name>``. An unknown program (or a subject with no attachment declaring it)
    is a 404; an ambiguous unqualified name, an ``update``-purpose name, an undeclared param
    or a program that fails to evaluate is a 422. Read-only.
    """
    subject = _subject(target_kind, target_name, kind, key)
    with _states_door():
        result = await _states().eval_template_jq(name, subject, program, params or {})
    return result.model_dump()


@operation(
    summary="Apply an update-purpose template_jq program to a subject's record",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError],
    response_model=TemplateJqApplyResult,
)
async def apply_state_template_jq(
    name: str,
    target_kind: str,
    target_name: str,
    kind: str,
    key: str,
    program: str,
    input_: Any = None,
    op_id: str | None = None,
) -> dict[str, Any]:
    """Apply an ``update``-purpose ``template_jq`` program to one subject.

    Its jq returns a template-relative op batch applied through the same chokepoint as a
    delta — regimes, the composing-shape guard, trace stamping and ``op_id`` idempotency all
    hold. ``program`` may be unqualified or ``<template>.<name>``. An unknown program is a
    404; an ambiguous unqualified name, an ``input``-purpose name, or a program that fails to
    evaluate or returns the wrong shape is a 422.
    """
    subject = _subject(target_kind, target_name, kind, key)
    with _states_door():
        result = await _states().apply_template_jq(
            name, subject, program, input_, op_id=op_id, origin=WriteOrigin(meta={"template_jq": program})
        )
    return result.model_dump()


@operation(
    summary="Replace a subject's record",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError],
    response_model=StateRecord,
)
async def replace_state_record(
    name: str, target_kind: str, target_name: str, kind: str, key: str, data: dict[str, Any]
) -> dict[str, Any]:
    """Replace a subject's whole document with ``data`` (validated against the effective schema)."""
    subject = _subject(target_kind, target_name, kind, key)
    with _states_door():
        view = await _states().replace(name, subject, data, origin=WriteOrigin())
    return view.model_dump()


@operation(
    summary="Merge into a subject's record",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError],
    response_model=StateRecord,
)
async def merge_state_record(
    name: str, target_kind: str, target_name: str, kind: str, key: str, patch: dict[str, Any]
) -> dict[str, Any]:
    """Shallow top-level merge of ``patch`` into a subject's document."""
    subject = _subject(target_kind, target_name, kind, key)
    with _states_door():
        view = await _states().merge(name, subject, patch, origin=WriteOrigin())
    return view.model_dump()


@operation(
    summary="Apply ops to a subject's record",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError],
    response_model=ApplyResult,
)
async def apply_state_record(
    name: str,
    target_kind: str,
    target_name: str,
    kind: str,
    key: str,
    ops: list[dict[str, Any]],
    op_id: str | None = None,
) -> dict[str, Any]:
    """Apply an ordered op batch to a subject's document.

    Refused if a whole-path write violates an attached path's regime; idempotent on a
    replayed ``op_id``.
    """
    subject = _subject(target_kind, target_name, kind, key)
    with _states_door():
        result = await _states().apply(name, subject, ops, op_id=op_id, origin=WriteOrigin())
    return result.model_dump()


@operation(
    summary="Erase a subject's record",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError],
    response_model=EraseAck,
)
async def erase_state_record(name: str, target_kind: str, target_name: str, kind: str, key: str) -> dict[str, Any]:
    """Erase a subject's record; a fresh read then returns ``null``."""
    subject = _subject(target_kind, target_name, kind, key)
    with _states_door():
        await _states().erase(name, subject, origin=WriteOrigin())
    return {"erased": True}


@operation(
    summary="Fold one subject into another",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError],
    response_model=FoldReport,
)
async def fold_state_record(
    name: str,
    target_kind: str,
    target_name: str,
    kind: str,
    key: str,
    into: dict[str, Any],
    mode: FoldMode,
) -> dict[str, Any]:
    """Fold this subject's record into the ``into`` subject under ``mode`` (an alias the reads resolve through).

    Refused on a self-fold, a cycle, or a merge that no longer validates.
    """
    subject = _subject(target_kind, target_name, kind, key)
    try:
        into_subject = StateSubject.model_validate(into)
    except ValidationError as exc:
        raise ValidationRejectedError(f"invalid fold target: {refusals_text(StateSubject, exc)}") from exc
    with _states_door():
        return await _states().fold(name, subject, into_subject, mode, origin=WriteOrigin())


@operation(
    summary="A subject's write audit trail",
    tags=["states"],
    errors=[
        BadRequestError,
        NotSupportedError,
        NotFoundError,
        ValidationRejectedError,
        ConflictError,
        UnavailableError,
    ],
    response_model=WritesPage,
)
async def list_state_writes(
    name: str,
    target_kind: str,
    target_name: str,
    kind: str,
    key: str,
    page_size: int = 200,
    cursor: str | None = None,
) -> dict[str, Any]:
    """One keyset page of a subject's write ledger.

    ``items`` (each entry's seq, timestamp, completed origin (door/actor/consumer/meta/run/
    turn) and the paths it touched) and the ``next_cursor`` the next page reads from (null on
    the last page).
    """
    subject = _subject(target_kind, target_name, kind, key)
    limit = page_limit(page_size, max_page_size=MAX_STATES_PAGE_SIZE)
    with _states_door():
        page = await _states().writes(name, subject, limit=limit, cursor=cursor)
    return page.model_dump(mode="json")


@operation(
    summary="A state's consumers",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError],
    response_model=StateConsumerList,
)
async def state_consumers(name: str) -> list[dict[str, Any]]:
    """Everything that binds the state — every registered consumer family — as the Consumers tab reads it.

    A consumer family the deployment cannot list is a labelled, muted row.
    """
    with _states_door():
        return [row.model_dump() for row in await _states().consumers(name)]


# --------------------------------------------------------------------------- #
# Templates (the sibling collection) + retention                              #
# --------------------------------------------------------------------------- #
@operation(
    summary="List state templates",
    tags=["states"],
    errors=[NotSupportedError],
    response_model=StateTemplateCatalog,
)
async def list_state_templates() -> list[dict[str, Any]]:
    """Every platform state-template document (the reusable schema fragments), each with the catalog columns.

    ``attached_to`` (the number of states it is attached on) and ``shipped_default``
    (whether it is an unedited shipped default).
    """
    with _states_door():
        return await _states().list_templates_catalog()


@operation(
    summary="Get a state template",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError],
    response_model=StateTemplateDocument,
)
async def get_state_template(name: str) -> dict[str, Any]:
    """One state-template document by name."""
    with _states_door():
        doc = await _states().get_template(name)
    if doc is None:
        raise NotFoundError(f"no state template named {name!r}")
    return doc.model_dump()


@operation(
    summary="Create or replace a state template",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, ValidationRejectedError, ConflictError],
    response_model=StateTemplateDocument,
)
async def put_state_template(name: str, document: dict[str, Any], replace: bool = False) -> dict[str, Any]:
    """Upload a state-template document; the ``name`` is taken from the path.

    An existing name without ``replace`` is refused so an overwrite is deliberate.
    """
    body = {**document, "name": name}
    try:
        doc = StateTemplateDocument.model_validate(body)
    except ValidationError as exc:
        raise ValidationRejectedError(
            f"invalid template document: {refusals_text(StateTemplateDocument, exc)}"
        ) from exc
    with _states_door():
        saved = await _states().put_template(doc, replace=replace)
    return saved.model_dump()


@operation(
    summary="Delete a state template",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ConflictError],
    response_model=StateDeleteResult,
)
async def delete_state_template(name: str) -> dict[str, Any]:
    """Delete a state-template document; refused while it is still attached."""
    with _states_door():
        existing = await _states().get_template(name)
        if existing is None:
            raise NotFoundError(f"no state template named {name!r}")
        await _states().delete_template(name)
    return {"deleted": True, "name": name}


@operation(
    summary="Prune expired state records",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, UnavailableError],
    response_model=PruneResult,
)
async def prune_state_retention() -> dict[str, Any]:
    """Delete every record past its state's ``retention_days`` horizon.

    Returns the per-state deleted counts and the saves held by a failed save whose records it kept.
    """
    with _states_door():
        return (await _states().prune_expired()).model_dump(mode="json")
