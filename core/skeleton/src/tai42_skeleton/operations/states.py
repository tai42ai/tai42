"""Operations for the subject-keyed state store and its sibling retention door.

Covers ``/api/states*`` and ``/api/state-retention/prune``; the template collection's operations are in
:mod:`tai42_skeleton.operations.state_templates`.
Thin, request-free operations over the ``tai42_app.states`` facet (the HTTP routes in
:mod:`tai42_skeleton.routers.states` are their adapters). Every operation runs its facet
call inside :func:`~tai42_skeleton.operations.states_door.states_door`, which maps the store's typed errors
(:mod:`tai42_contract.states.errors`) to the operation error the adapter answers with —
501 not-configured, 404 not-found, 409 exists/in-use/conflict/narrows/migration-failed, 422
schema/subject/regime/path/value/migration-program, 503 a pending save not finished in time —
so one mapping governs every door.

A write door supplies an empty :class:`~tai42_contract.states.WriteOrigin`: the platform
write chokepoint completes it from the state context the request's route deposited (its
door's name and the request principal), so the audit ledger records who wrote through the
API without the door forging provenance.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.errors import UnavailableError
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.states import (
    ApplyResult,
    AttachBody,
    RecordCheckPage,
    RecordValidation,
    StateDeclaration,
    StateRecord,
    StateSubject,
    TemplateJqApplyResult,
    TemplateJqResult,
    WriteOrigin,
    WritesPage,
)
from tai42_contract.states.attachments import StateAttachmentRow

from tai42_skeleton.operations._paging import page_limit
from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    NotSupportedError,
    ValidationRejectedError,
)
from tai42_skeleton.operations.holders import detach_holders, holders_preview
from tai42_skeleton.operations.ownership_acts import OWNER_ACT_ERRORS, USE_ERRORS
from tai42_skeleton.operations.response_models.holders import HoldersPreview
from tai42_skeleton.operations.response_models.states import (
    DEFAULT_STATES_PAGE_SIZE,
    AttachAck,
    AttachCheck,
    AttachUpdateAck,
    DetachAck,
    EraseAck,
    FoldReport,
    PruneResult,
    ServedStateView,
    StateAttachmentList,
    StateConsumerList,
    StateDeclarationList,
    StateDeclarationPutResponse,
    StateDeleteResult,
    StateDetachRequest,
    StateMigrationList,
    StatePutRequest,
    StateRecordOrNull,
    StateSearchPage,
    StateStats,
    StateSubjectsPage,
    StateSubjectsQuery,
    StateWritesQuery,
)
from tai42_skeleton.operations.states_door import parse_migration, states_door, states_facet
from tai42_skeleton.ownership.holders import holders_refusal, holders_view
from tai42_skeleton.states.service.records import FoldMode
from tai42_skeleton.states.views import with_owner_name, with_owner_names

#: The largest page a paged states door serves. A larger ``page_size`` is capped to it, never refused.
MAX_STATES_PAGE_SIZE = 500


def _subject(target_kind: str, target_name: str, kind: str, key: str) -> StateSubject:
    """Build a :class:`StateSubject` from the record route's path segments.

    A malformed segment (a bad target kind, an over-long key) is a 422 rejected input.
    """
    return validate_body(
        StateSubject,
        {"target_kind": target_kind, "target_name": target_name, "kind": kind, "key": key},
        "subject",
        error=ValidationRejectedError,
    )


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
    """The declared states in the caller's reach, base + composed effective schema included.

    Each carries its ``updated_at`` timestamp, the Updated column, and names its owner, whether it is
    enabled and whom it is shared with.
    """
    with states_door():
        return await with_owner_names(await states_facet().served_declarations())


@operation(
    summary="Get a state",
    tags=["states"],
    errors=[NotSupportedError, RecordOutOfReachError],
    response_model=ServedStateView,
)
async def get_state(name: str) -> dict[str, Any]:
    """One state's served declaration.

    Base ``schema``, ``effective_schema``, ``subject_kinds``, ``default_subject_kind``, its
    ``attachments``, computed ``regimes``, ``updated_at`` (the ISO timestamp of its last
    write), its owner, whether it is enabled and whom it is shared with.
    """
    with states_door():
        return await with_owner_name(await states_facet().served_declaration(name))


@operation(
    summary="Create or re-declare a state",
    tags=["states"],
    destructive=True,
    errors=[
        NotSupportedError,
        ValidationRejectedError,
        ConflictError,
        NotFoundError,
        UnavailableError,
        *OWNER_ACT_ERRORS,
    ],
    request_model=StatePutRequest,
    response_model=StateDeclarationPutResponse,
)
async def put_state(name: str, declaration: dict[str, Any], migration: dict[str, Any] | None = None) -> dict[str, Any]:
    """Upsert a state declaration; the ``name`` is taken from the path.

    With records present the new schema must be compatible: an added optional field, an added
    choice value, a loosened limit or a reworded description is accepted; a removed or renamed
    field, a tightened type, a new required field or a removed choice value is refused, and so is
    any schema a stored record does not fit. The state's pending saves are applied first. A re-declare that
    removes a subject kind a held save writes, or whose schema refuses the document a held save was staged with, is
    refused; an accepted one names the held saves in ``held``. A save of writes on a reply's outcome has no document
    before it is applied: a schema that refuses what it then writes fails that save.

    ``migration`` (``{"program": "<jq>"}``) lets an existing state take a schema that narrows: the program runs once
    per stored document (``.`` is the document, ``$subject`` its subject) and emits the document in the new shape.
    Every document is rewritten and checked against the new schema in one transaction, or nothing changes and the
    refusal names the first record that failed; writes to the state wait meanwhile. Any held save refuses a
    re-declare that carries a migration. ``migrated`` answers how many documents were rewritten.
    """
    body = {**declaration, "name": name}
    decl = validate_body(StateDeclaration, body, "declaration", error=ValidationRejectedError)
    rewrite = parse_migration(migration)
    with states_door():
        try:
            saved = await states_facet().put_declaration(decl, migration=rewrite, origin=WriteOrigin())
        except ValueError as exc:
            # ``effective_schema`` supplied by a client (computed by the platform) is a
            # rejected input, not a store fault.
            raise ValidationRejectedError(str(exc)) from exc
    return {
        **saved.declaration.model_dump(mode="json"),
        "version": saved.version,
        "held": [h.model_dump(mode="json") for h in saved.held],
        "migrated": saved.migrated,
    }


@operation(
    summary="Delete a state",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ConflictError, UnavailableError, *OWNER_ACT_ERRORS],
    response_model=StateDeleteResult,
)
async def delete_state(name: str) -> dict[str, Any]:
    """Delete a state with its records, attachments and aliases.

    Refused while a consumer binds it or a save on it, other than a parked one, is not applied.
    """
    with states_door():
        await states_facet().delete_declaration(name)
    return {"deleted": True, "name": name}


@operation(
    summary="A state's record statistics",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError, UnavailableError, RecordOutOfReachError],
    response_model=StateStats,
)
async def state_stats(name: str) -> dict[str, Any]:
    """Record counts for a state — the total and the per-subject-kind breakdown."""
    with states_door():
        return await states_facet().stats(name)


@operation(
    summary="A state's migration history",
    tags=["states"],
    errors=[NotSupportedError, RecordOutOfReachError],
    response_model=StateMigrationList,
)
async def list_state_migrations(name: str) -> list[dict[str, Any]]:
    """Every migration applied to the state, newest first.

    Each names the declaration versions it moved between, its jq program, how many records it rewrote, when, and the
    door and actor that asked for it.
    """
    with states_door():
        return [entry.model_dump(mode="json") for entry in await states_facet().list_migrations(name)]


# --------------------------------------------------------------------------- #
# Attachments                                                                  #
# --------------------------------------------------------------------------- #
async def _served_attachment(name: str, template: str) -> dict[str, Any]:
    """``template``'s attachment on ``name``, once the state's READ is asked; a 404 where it is not attached."""
    with states_door():
        rows = await states_facet().served_attachments(name, template=template)
    if not rows:
        raise NotFoundError(f"template {template!r} is not attached on state {name!r}")
    return rows[0]


@operation(
    summary="List a state's attachments",
    tags=["states"],
    errors=[NotSupportedError, RecordOutOfReachError],
    response_model=StateAttachmentList,
)
async def list_state_attachments(name: str) -> list[dict[str, Any]]:
    """Every template attached on the state — its path, its parameters as given, and its declarations.

    ``attached`` is what the attached template declares of its programs and inputs, never a program's text, and
    ``null`` where no template stands under the name.
    """
    with states_door():
        return await states_facet().served_attachments(name)


@operation(
    summary="Get a state's attachment",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError, RecordOutOfReachError],
    response_model=StateAttachmentRow,
)
async def get_state_attachment(name: str, template: str) -> dict[str, Any]:
    """One template's attachment on the state — its path, its parameters as given, and its declarations.

    The same row the list serves. A template not attached on the state is a 404.
    """
    return await _served_attachment(name, template)


@operation(
    summary="Attach a template on a state",
    tags=["states"],
    destructive=True,
    errors=[
        NotSupportedError,
        NotFoundError,
        ValidationRejectedError,
        ConflictError,
        UnavailableError,
        *OWNER_ACT_ERRORS,
    ],
    request_model=AttachBody,
    response_model=AttachAck,
)
async def attach_state_template(name: str, template: str, body: dict[str, Any]) -> dict[str, Any]:
    """Attach ``template`` on the state at the body's ``path`` with its parameters and static declarations.

    Recomposes and validates the effective schema in one transaction. Over stored records a schema that removes or
    narrows a field, or that a record does not fit, is refused unless the body's ``migration``
    (``{"program": "<jq>"}``) rewrites them, as on a re-declare. ``version`` answers the declaration's new version and
    ``migrated`` how many documents were rewritten.
    """
    attach_body = validate_body(AttachBody, body, "attach body", error=ValidationRejectedError)
    with states_door():
        saved = await states_facet().attach(name, template, attach_body, origin=WriteOrigin())
    return {"attached": True, "state": name, "template": template, **saved.model_dump(mode="json")}


@operation(
    summary="Check a template's attach on a state",
    tags=["states"],
    errors=[
        NotSupportedError,
        NotFoundError,
        ValidationRejectedError,
        ConflictError,
        *USE_ERRORS,
    ],
    request_model=AttachBody,
    response_model=AttachCheck,
)
async def check_state_attach(name: str, template: str, body: dict[str, Any]) -> dict[str, Any]:
    """Whether the attach of ``template`` with this body would be admitted, writing nothing.

    A refused one answers the attach's own refusal. Whether each stored record fits, and what a ``migration`` makes of
    them, is judged by the attach alone.
    """
    attach_body = validate_body(AttachBody, body, "attach body", error=ValidationRejectedError)
    with states_door():
        await states_facet().check_attach(name, template, attach_body)
    return {"state": name, "template": template, "admitted": True}


@operation(
    summary="Update an attachment's declarations",
    tags=["states"],
    destructive=True,
    errors=[
        NotSupportedError,
        NotFoundError,
        ValidationRejectedError,
        ConflictError,
        UnavailableError,
        *OWNER_ACT_ERRORS,
    ],
    response_model=AttachUpdateAck,
)
async def update_state_attachment(
    name: str, template: str, declarations: dict[str, Any], options: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Replace an attachment's static declaration values.

    ``options`` is a per-operation bag of directives for the attach reconcilers, never stored; its
    ``close`` key, the close input the template's ``reconcile.input`` declares (``{}`` when it
    declares none), closes the open records the new declarations orphan. Without it an update that
    orphans records is refused with their list. Re-runs the attach validators and reconcilers
    and recomposes the effective schema.
    """
    with states_door():
        held = await states_facet().update_attachment_declarations(name, template, declarations, options=options)
    return {"updated": True, "state": name, "template": template, "held": [h.model_dump(mode="json") for h in held]}


@operation(
    summary="List live holders of a state's template attachment",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError, RecordOutOfReachError],
    response_model=HoldersPreview,
)
async def state_template_referees(name: str, template: str) -> dict[str, Any]:
    """Every live door binding a detach of ``template`` from ``name`` would be refused on — the gate's own gather.

    404 for an unknown state or an unattached template; a referee raising propagates loudly,
    exactly as at the gate.
    """
    await _served_attachment(name, template)
    holders = await detach_holders(name, template)
    return await holders_preview("detach", holders)


@operation(
    summary="Detach a template from a state",
    tags=["states"],
    destructive=True,
    errors=[
        NotSupportedError,
        NotFoundError,
        ConflictError,
        ValidationRejectedError,
        UnavailableError,
        *OWNER_ACT_ERRORS,
    ],
    request_model=StateDetachRequest,
    response_model=DetachAck,
)
async def detach_state_template(name: str, template: str, migration: dict[str, Any] | None = None) -> dict[str, Any]:
    """Remove a template's attachment and recompose the effective schema.

    Over stored records the template's fields are lost, so ``migration`` (``{"program": "<jq>"}``) must say what
    becomes of their data, as on a re-declare: ``del(.notes)`` drops it. No data is dropped without one. The body is
    optional. ``version`` answers the declaration's new version and ``migrated`` how many documents were rewritten.

    A template still named by a live door binding (a preset version, a conversation config, a
    hook, a schedule, a plugin's binding) is a 409 that detaches nothing and lists those
    holders, so a binding never faults at run time on a template detached out from under it.
    """
    rewrite = parse_migration(migration)
    await _served_attachment(name, template)
    holders = await detach_holders(name, template)
    if holders:
        raise await holders_refusal(
            f"template {template!r} on state {name!r} cannot be detached", holders, "change those bindings first"
        )
    with states_door():
        saved = await states_facet().detach(name, template, migration=rewrite, origin=WriteOrigin())
    return {"detached": True, "state": name, "template": template, **saved.model_dump(mode="json")}


# --------------------------------------------------------------------------- #
# Subjects + records                                                           #
# --------------------------------------------------------------------------- #
@operation(
    summary="List a state's subjects",
    tags=["states"],
    errors=[BadRequestError, NotSupportedError, NotFoundError, UnavailableError, *USE_ERRORS],
    request_model=StateSubjectsQuery,
    response_model=StateSubjectsPage,
)
async def list_state_subjects(
    name: str, kind: str | None = None, page_size: int = DEFAULT_STATES_PAGE_SIZE, cursor: str | None = None
) -> dict[str, Any]:
    """A keyset page of the subjects holding a record for the state, optionally one ``kind``."""
    limit = page_limit(page_size, max_page_size=MAX_STATES_PAGE_SIZE)
    with states_door():
        return await states_facet().list_subjects(name, kind=kind, limit=limit, cursor=cursor)


@operation(
    summary="Search a state's records",
    tags=["states"],
    errors=[BadRequestError, NotSupportedError, NotFoundError, UnavailableError, *USE_ERRORS],
    response_model=StateSearchPage,
)
async def search_state_records(
    name: str, filters: dict[str, Any], page_size: int = DEFAULT_STATES_PAGE_SIZE, cursor: str | None = None
) -> dict[str, Any]:
    """A keyset page of records whose document contains ``filters`` (a JSON containment match)."""
    limit = page_limit(page_size, max_page_size=MAX_STATES_PAGE_SIZE)
    with states_door():
        return await states_facet().search(name, filters, limit=limit, cursor=cursor)


@operation(
    summary="Validate a candidate record against a state's schema",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, *USE_ERRORS],
    response_model=RecordValidation,
)
async def validate_state_record(name: str, data: Any) -> dict[str, Any]:
    """Check a candidate document against the state's effective schema without storing it.

    The request body IS the document (any JSON). A document that does not fit is answered with a
    ``200`` body ``{fits: false, reasons: [...]}`` naming every misfit; a non-object body or an
    effective schema with a broken ``$ref`` is a ``422``, and an undeclared state a ``404``.
    """
    with states_door():
        result = await states_facet().validate_record(name, data)
    return result.model_dump()


@operation(
    summary="Check a state's stored records against its schema",
    tags=["states"],
    errors=[BadRequestError, NotSupportedError, NotFoundError, UnavailableError, *USE_ERRORS],
    request_model=StateSubjectsQuery,
    response_model=RecordCheckPage,
)
async def check_state_records(
    name: str, kind: str | None = None, page_size: int = DEFAULT_STATES_PAGE_SIZE, cursor: str | None = None
) -> dict[str, Any]:
    """A keyset page of the stored records that do NOT fit the state's current effective schema.

    ``checked`` reports how many records the page read; ``items`` are only the misfits, each with
    every reason. Pages like the subjects listing (optionally one ``kind``); ``held`` names the
    saves held by a failed save or by a reply's outcome that the page skipped.
    """
    limit = page_limit(page_size, max_page_size=MAX_STATES_PAGE_SIZE)
    with states_door():
        page = await states_facet().check_records(name, kind=kind, limit=limit, cursor=cursor)
    return page.model_dump(mode="json")


@operation(
    summary="Read a subject's record",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError, *USE_ERRORS],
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
    with states_door():
        view = await states_facet().read(name, subject)
    return None if view is None else view.model_dump()


@operation(
    summary="Evaluate an input-purpose template_jq program for a subject",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError, *USE_ERRORS],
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
    with states_door():
        result = await states_facet().eval_template_jq(name, subject, program, params or {})
    return result.model_dump()


@operation(
    summary="Apply an update-purpose template_jq program to a subject's record",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError, *USE_ERRORS],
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
    with states_door():
        result = await states_facet().apply_template_jq(
            name, subject, program, input_, op_id=op_id, origin=WriteOrigin(meta={"template_jq": program})
        )
    return result.model_dump()


@operation(
    summary="Replace a subject's record",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError, *USE_ERRORS],
    response_model=StateRecord,
)
async def replace_state_record(
    name: str, target_kind: str, target_name: str, kind: str, key: str, data: dict[str, Any]
) -> dict[str, Any]:
    """Replace a subject's whole document with ``data`` (validated against the effective schema).

    The request's whole body is the document itself: a body ``{"data": {...}}`` stores a document
    whose one field is ``data``.
    """
    subject = _subject(target_kind, target_name, kind, key)
    with states_door():
        view = await states_facet().replace(name, subject, data, origin=WriteOrigin())
    return view.model_dump()


@operation(
    summary="Merge into a subject's record",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError, *USE_ERRORS],
    response_model=StateRecord,
)
async def merge_state_record(
    name: str, target_kind: str, target_name: str, kind: str, key: str, patch: dict[str, Any]
) -> dict[str, Any]:
    """Shallow top-level merge of ``patch`` into a subject's document.

    The request's whole body is the patch itself: a body ``{"patch": {...}}`` sets a field named
    ``patch``.
    """
    subject = _subject(target_kind, target_name, kind, key)
    with states_door():
        view = await states_facet().merge(name, subject, patch, origin=WriteOrigin())
    return view.model_dump()


@operation(
    summary="Apply ops to a subject's record",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError, *USE_ERRORS],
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
    with states_door():
        result = await states_facet().apply(name, subject, ops, op_id=op_id, origin=WriteOrigin())
    return result.model_dump()


@operation(
    summary="Erase a subject's record",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError, *USE_ERRORS],
    response_model=EraseAck,
)
async def erase_state_record(name: str, target_kind: str, target_name: str, kind: str, key: str) -> dict[str, Any]:
    """Erase a subject's record; a fresh read then returns ``null``."""
    subject = _subject(target_kind, target_name, kind, key)
    with states_door():
        await states_facet().erase(name, subject, origin=WriteOrigin())
    return {"erased": True}


@operation(
    summary="Fold one subject into another",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ValidationRejectedError, ConflictError, UnavailableError, *USE_ERRORS],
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
    into_subject = validate_body(StateSubject, into, "fold target", error=ValidationRejectedError)
    with states_door():
        return await states_facet().fold(name, subject, into_subject, mode, origin=WriteOrigin())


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
        *USE_ERRORS,
    ],
    request_model=StateWritesQuery,
    response_model=WritesPage,
)
async def list_state_writes(
    name: str,
    target_kind: str,
    target_name: str,
    kind: str,
    key: str,
    page_size: int = DEFAULT_STATES_PAGE_SIZE,
    cursor: str | None = None,
) -> dict[str, Any]:
    """One keyset page of a subject's write ledger.

    ``items`` (each entry's seq, timestamp, completed origin (door/actor/consumer/meta/run/
    turn) and the paths it touched) and the ``next_cursor`` the next page reads from (null on
    the last page).
    """
    subject = _subject(target_kind, target_name, kind, key)
    limit = page_limit(page_size, max_page_size=MAX_STATES_PAGE_SIZE)
    with states_door():
        page = await states_facet().writes(name, subject, limit=limit, cursor=cursor)
    return page.model_dump(mode="json")


@operation(
    summary="A state's consumers",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError, RecordOutOfReachError],
    response_model=StateConsumerList,
)
async def state_consumers(name: str) -> list[dict[str, Any]]:
    """Every holder of the state: the records whose binding names it or that run a state tool on it.

    The holders the caller may not read are one count holder per kind, never named.
    """
    with states_door():
        view = await holders_view(await states_facet().consumers(name))
        return [holder.model_dump() for holder in view.rows]


# --------------------------------------------------------------------------- #
# Retention                                                                   #
# --------------------------------------------------------------------------- #
@operation(
    summary="Prune expired state records",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, UnavailableError],
    response_model=PruneResult,
)
async def prune_state_retention() -> dict[str, Any]:
    """Delete every record past its state's retention.

    A state's retention is its ``retention_days``, else the deployment's default; with neither, its
    records are kept forever. A record that a save not yet applied writes is kept; a parked save keeps none. Returns
    the per-state deleted counts and the saves found held by a failed save or by a reply's
    outcome before the delete, except one the asking turn itself holds.
    """
    with states_door():
        return (await states_facet().prune_expired()).model_dump(mode="json")
