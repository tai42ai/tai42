"""``AppStates`` — the subject-keyed state store namespace (``app.states``)."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from tai42_contract.jq_library import FunctionText
from tai42_contract.ownership import PrincipalId
from tai42_contract.states.consumer_seams import AttachReconciler, AttachValidator, ConsumerLister
from tai42_contract.states.errors import StateNotFoundError, ValueValidationError
from tai42_contract.states.migration import StateMigration
from tai42_contract.states.models import (
    ApplyResult,
    AttachBody,
    StateBatchWrite,
    StateContext,
    StateDeclaration,
    StateRecord,
    StateSubject,
    StateTemplateDocument,
    TemplateJqApplyResult,
    TemplateJqCall,
    TemplateJqResult,
    UnitCommitResult,
    WriteOrigin,
    WritesPage,
)
from tai42_contract.states.pending import (
    HeldPendingSave,
    PruneResult,
    RecordCheckPage,
    StateAttached,
    StateDeclarationSaved,
    StateDetached,
    StateTemplateSaved,
)
from tai42_contract.states.rendered import (
    RenderedAttachment,
    RenderedStateTemplate,
    ResolvedTemplateJq,
    TemplateJqReference,
)
from tai42_contract.states.unit import StateUnit
from tai42_contract.states.validation import RecordValidation

if TYPE_CHECKING:
    from tai42_contract.tools import ReferenceHolder


@runtime_checkable
class AppStates(Protocol):
    """The subject-keyed state store namespace (``app.states``).

    The door-agnostic contract every door and tool reads and writes a subject's document through.
    The store takes a full :class:`~tai42_contract.states.StateSubject` and refuses
    anything less; subject resolution happens once per door, never here. Every write
    door supplies a :class:`~tai42_contract.states.WriteOrigin` carrying only what a
    consumer knows — the platform completes it (``door``/``actor``/``turn_id``) at this
    chokepoint, so the audit ledger is never optional or forgeable. While the ``states``
    component's database is unbound every method raises
    :class:`~tai42_contract.states.StatesNotConfiguredError` (501), never an empty read.

    Every method that names a state or a template asks the ownership gate, but one that says it asks
    nothing. The asked principal is the acting one, or the ``principal`` a caller names for a name its
    record holds. A read of a declaration, its attachments, its counts or its holders, or of a template, asks READ; a
    declaration's or a template's write, and an attachment's, EDIT; a delete, DELETE; a record's every
    act, USE. A state or template out of reach is refused as one that does not exist, with
    :class:`~tai42_contract.ownership.RecordOutOfReachError`, and one its owner disabled with
    :class:`~tai42_contract.ownership.RecordDisabledError`; a state absent for a named ``principal`` is
    refused as deleted. An act that validates, writes or evaluates records asks the USE of each attached
    template too, of the state's owner, and refuses one that is deleted. An act on a caller's bound
    transaction asks nothing.
    """

    # --- Declarations ---
    async def list_declarations(self) -> list[StateDeclaration]:
        """The declared states the acting principal reads."""
        ...

    async def get_declaration(self, name: str) -> StateDeclaration:
        """The declaration named ``name``."""
        ...

    async def put_declaration(
        self, decl: StateDeclaration, *, migration: StateMigration | None = None, origin: WriteOrigin | None = None
    ) -> StateDeclarationSaved:
        """Declare or re-declare a state and return the stored declaration with the held saves it was accepted beside.

        A compatible re-declare (an added optional field, choice value or subject kind, a
        loosened limit, a reworded description) is applied in place. While records exist, a
        schema that removes or narrows a field or that a stored record does not fit raises
        :class:`~tai42_contract.states.SchemaNarrowsError`, and removing a subject kind
        still present in records raises :class:`~tai42_contract.states.DeclarationInUseError`.
        Never a silent overwrite. The state's pending saves are applied first. A re-declare that
        removes a subject kind a save held by a failed save or by a reply's outcome writes, or whose
        schema refuses the document such a save was staged with, raises
        :class:`~tai42_contract.states.DeclarationInUseError`; an accepted one names the save in
        ``held``. A save of writes on a reply's outcome has no document before it is applied: a
        schema that refuses what it then writes fails that save. A save the re-declare
        did not count, written meanwhile or held for the asking turn's own reply, raises
        :class:`~tai42_contract.states.DeclarationInUseError`; retry once it is applied.

        ``migration`` rewrites every stored document into the new shape in the re-declare's own
        transaction, so a schema that narrows is accepted: each result is validated against the new
        effective schema, and the first one that fails raises
        :class:`~tai42_contract.states.MigrationFailedError` with nothing changed. A program that does
        not compile, or a state that is not declared, raises
        :class:`~tai42_contract.states.MigrationProgramError`. A removed subject kind is refused as
        without a migration, and any held save refuses. Each rewritten record gets one write-ledger row
        completed from ``origin``, which a caller with no provenance of its own leaves out; without a
        migration no record is written and ``origin`` is not read.
        """
        ...

    async def delete_declaration(self, name: str) -> None:
        """Delete a state with its records and attachments.

        Raises :class:`~tai42_contract.states.DeclarationInUseError` when a consumer still binds it, or
        when a save on it, other than a parked one, is not applied yet. The state's pending saves are
        applied first; a failed one raises
        :class:`~tai42_contract.states.StatePendingSaveFailedError`, and one still not applied
        when the wait runs out raises :class:`~tai42_contract.states.StatePendingSaveTimeoutError`.
        """
        ...

    async def stats(self, name: str) -> dict[str, Any]:
        """Counts for a state — records, subjects by kind, consumers — for the listing.

        Counted over committed records; ``held`` lists the saves held by a failed save or by a
        reply's outcome that the counts do not include (each a :class:`~tai42_contract.states.HeldPendingSave` dump).
        """
        ...

    # --- Templates ---
    async def list_templates(self) -> list[StateTemplateDocument]:
        """The stored platform template documents the acting principal reads."""
        ...

    async def get_template(self, name: str) -> StateTemplateDocument:
        """The template document named ``name``.

        The read a consumer's own sibling document validates against.
        """
        ...

    async def put_template(
        self,
        doc: StateTemplateDocument,
        *,
        replace: bool,
        jq: str | None = None,
        migration: StateMigration | None = None,
        origin: WriteOrigin | None = None,
    ) -> StateTemplateSaved:
        """Store a template document with its jq file and return it (``replace`` to overwrite an existing name).

        ``jq`` is the text of the template's jq library file, whose defs the document's programs
        call; ``None`` stores no file, and a replace removes the one the template had. The file's
        defs, and the document's programs against the library with this file, are compiled before
        anything is written; a refusal names the file and def or the program, and writes nothing.
        No other stored program is compiled: one that calls a def the replace changes or removes
        fails when it runs. Runs every registered attach
        validator over each live attachment before the write, so a consumer's data-dependent
        check still fires here; a raise leaves the stored document untouched. Overwriting an
        existing name without ``replace`` raises :class:`~tai42_contract.states.TemplateExistsError`.

        A replace recomposes the effective schema of every state the template is attached to, each
        judged over its own records as a re-declare is:
        :class:`~tai42_contract.states.SchemaNarrowsError` names the first state of the caller's it would
        narrow. States of others that refuse it are counted, never named, in a
        :class:`~tai42_contract.states.TemplateInUseError`.
        ``migration`` rewrites the subtree at the attach path of every stored document of every
        attached state, all in the replace's own transaction, so a failure in one state leaves every
        state and the template untouched. ``migration`` and ``origin`` are otherwise as on
        :meth:`put_declaration`.
        """
        ...

    async def delete_template(self, name: str) -> None:
        """Delete a template document and its jq file.

        Raises :class:`~tai42_contract.states.TemplateInUseError` while it is still attached, naming the
        caller's states and counting those of others; a
        removal of a jq file that a stored object names is refused with nothing deleted. A stored
        program that calls a def of the file is not looked for, and fails when it runs.
        """
        ...

    async def get_rendered_template(self, name: str) -> RenderedStateTemplate | None:
        """The stored template ``name`` rendered — every body as jq text, the input programs ordered.

        ``None`` when no such template is stored. A body that cannot be rendered raises
        :class:`~tai42_contract.states.TemplateValidationError` naming the template. Asks nothing.
        """
        ...

    async def rendered_attachments(self, state: str) -> list[RenderedAttachment]:
        """Every attachment on ``state`` whose template stands, with it rendered, ordered by template name.

        ``parameters`` are the effective ones. Raises :class:`~tai42_contract.states.StateNotFoundError` for an
        undeclared state. Asks nothing.
        """
        ...

    async def render_template(self, doc: StateTemplateDocument) -> RenderedStateTemplate:
        """Render a candidate template document that is not stored (its ``version`` is ``"candidate"``).

        Validates the document as the acting principal's store would; a refusal raises
        :class:`~tai42_contract.states.TemplateValidationError`.
        """
        ...

    # --- Resolution ---
    async def resolve_template_jq(
        self,
        state: str,
        name: str,
        *,
        purpose: Literal["input", "update"],
        declared: Collection[str] = (),
    ) -> ResolvedTemplateJq:
        """Resolve the ``template_jq`` reference ``name`` on ``state`` to the program a ``purpose`` call would run.

        ``<template>.<name>`` resolves to that template's program; an unqualified ``name`` to the one
        template that declares it across every attachment on the state. ``declared`` names templates
        a caller is about to attach: each one not attached yet is resolved as if attached at
        ``[<template>]``. A template not attached (nor declared), or no such program, raises
        :class:`~tai42_contract.states.StateNotFoundError`; a name two templates declare, or a
        program whose purpose is not ``purpose``, raises
        :class:`~tai42_contract.states.ValueValidationError`. The rule every ``template_jq`` door
        evaluates and applies by, so a reference accepted here resolves the same way at run time. Asks
        nothing.
        """
        ...

    async def resolve_template_jq_batch(
        self, refs: Sequence[TemplateJqReference]
    ) -> list[ResolvedTemplateJq | StateNotFoundError | ValueValidationError]:
        """Resolve every reference in ``refs`` in one call, each by :meth:`resolve_template_jq`'s rules.

        Returns one item per reference, in order: its resolution, or the
        :class:`~tai42_contract.states.StateNotFoundError` /
        :class:`~tai42_contract.states.ValueValidationError` :meth:`resolve_template_jq` raises for
        it, with the same message, so one refused reference never hides the others' verdicts. One
        statement reads every named state's declaration version, and each reference resolves against
        its state's catalog at that version; a write that lands on a state during the call can make
        any reference on that state read the catalog's current rows and resolve against the newer
        version. Any other failure raises for the whole call. Asks nothing.
        """
        ...

    async def resolve_subject(
        self, state: str, ref: str | Mapping[str, Any] | None, *, principal: PrincipalId | None = None
    ) -> StateSubject:
        """Resolve a subject reference for ``state`` into a full :class:`~tai42_contract.states.StateSubject`.

        A mapping with both ``target_kind`` and ``target_name`` is the full subject; a ``{kind, key}``
        mapping takes its target from the ambient :meth:`context`; a key string takes the state's
        ``default_subject_kind`` and the ambient target; ``None`` takes the ambient candidate for
        the state's ``default_subject_kind``. A reference that cannot be resolved — one target field
        without the other, no ambient context where one is needed, a blank key, no ambient
        candidate, a malformed mapping, any other shape — raises
        :class:`~tai42_contract.states.SubjectRefusedError` naming the rule. ``principal`` is the one USE
        on the state is asked of; ``None``, the acting principal. A state that is gone is refused to a
        ``principal`` named with :class:`~tai42_contract.ownership.HeldNameGoneError`. A mapping reads no
        declaration and asks nothing: the act on the subject it addresses asks.
        """
        ...

    # --- Attachments ---
    async def assert_usable(self, states: Iterable[str]) -> None:
        """Assert the acting principal may use each of ``states``, as the save of a binding naming them does.

        Raises :class:`~tai42_contract.ownership.RecordOutOfReachError` for a state they do not reach or none
        declares, and :class:`~tai42_contract.ownership.RecordDisabledError` for a disabled one.
        """
        ...

    async def assert_templates_usable(self, state: str, templates: Collection[str]) -> None:
        """Assert the owner of ``state`` may use each of ``templates`` attached on it, whoever asks.

        For the save of a binding that attaches a template or calls a program of it. A template not attached on
        ``state`` is not asked: its attach asks it. Raises the refusals of :meth:`assert_usable` for a template, and
        for one no document stands under the words of a held name whose record is gone. An undeclared state raises
        :class:`~tai42_contract.states.StateNotFoundError`.
        """
        ...

    async def list_attachments(self, state: str | None = None, *, template: str | None = None) -> list[dict[str, Any]]:
        """Attachment rows filtered by ``state``, by ``template``, or every attachment when both are ``None``.

        Each row is a :class:`~tai42_contract.states.StateAttachmentRow` dump. Asks nothing.
        """
        ...

    async def attach(
        self, state: str, template: str, body: AttachBody, *, origin: WriteOrigin | None = None
    ) -> StateAttached:
        """Attach ``template`` on ``state`` at ``body.path``, recomposing the effective schema in one transaction.

        Asks the template's USE beside the state's EDIT.

        Judged with the template's defaults filled in; stores the parameters and declarations as given. Runs
        every registered attach validator before the write; a raise refuses the door with the validator's
        message. Overlapping fragments raise :class:`~tai42_contract.states.AttachConflictError`. The answer
        names the saves held by a failed save or by a reply's outcome whose subjects the validators and
        reconcilers read over their committed records.

        The recomposed schema is judged over the stored records as a re-declare's is
        (:class:`~tai42_contract.states.SchemaNarrowsError`), and ``body.migration`` rewrites them as
        there. The reconcilers run first, so the program and the schema see the documents they leave.
        ``origin`` completes the write-ledger rows of the migration, as on :meth:`put_declaration`.
        """
        ...

    async def check_attach(self, state: str, template: str, body: AttachBody) -> None:
        """Admit the attach ``attach`` would perform, without writing.

        The same path, conflict, value, schema and attach-validator refusals, raised the same way, and the
        refusal of a recomposed schema that narrows the stored one over records. Whether each stored record
        fits, and what a migration makes of it, is judged by the attach itself.
        """
        ...

    async def functions_of_attach(self, state: str, template: str, body: AttachBody) -> list[FunctionText]:
        """The jq library functions ``attach`` would make, without writing; empty for a template with no input program.

        Refused as the attach is, by what decides the functions:
        the asks for the state and the template;
        :class:`~tai42_contract.states.AttachConflictError` for a path the attach refuses, a template already attached
        on the state or a function another attachment makes; :class:`~tai42_contract.states.TemplateValidationError`
        for a parameter or a declaration the attach refuses. The recomposed schema, ``body.migration`` and the attach
        validators are not judged here (:meth:`check_attach`).
        """
        ...

    async def update_attachment_declarations(
        self, state: str, template: str, declarations: dict[str, Any], *, options: dict[str, Any] | None = None
    ) -> list[HeldPendingSave]:
        """Replace an attachment's declaration values, recomposing the effective schema before the write.

        Asks the template's USE of the state's owner beside the state's EDIT. Re-runs every registered attach
        validator and reconciler before the write. ``options`` is a per-operation directive bag passed to the
        reconcilers for THIS operation only, never stored or served back (``None`` is an empty bag). The platform's
        reconciler reads its ``close`` key: the close input the template's ``reconcile.input``
        declares, whose presence closes the records the new declarations orphan. Returns the saves
        held by a failed save or by a reply's outcome whose subjects were read over their committed records.
        """
        ...

    async def detach(
        self,
        state: str,
        template: str,
        *,
        migration: StateMigration | None = None,
        origin: WriteOrigin | None = None,
    ) -> StateDetached:
        """Remove an attachment and recompose the state's effective schema, asking nothing of the template.

        Over stored records the fragment's fields are lost, so the detach raises
        :class:`~tai42_contract.states.SchemaNarrowsError` unless ``migration`` says what becomes of their
        data. ``migration`` and ``origin`` are as on :meth:`put_declaration`.
        """
        ...

    async def take_back_attachment(self, state: str, template: str) -> None:
        """Remove an attachment the calling save made and did not complete, leaving the state's records as they are.

        Once a stored record holds a value at the attachment's path, raises
        :class:`~tai42_contract.states.SchemaNarrowsError` and the attachment stays. A template not
        attached on the state raises :class:`~tai42_contract.states.StateNotFoundError`. Asks nothing.
        """
        ...

    # --- Records ---
    async def read(
        self, state: str, subject: StateSubject, *, principal: PrincipalId | None = None
    ) -> StateRecord | None:
        """The record for ``subject`` (resolving a fold to its canonical subject), or ``None`` when none exists.

        An unknown person or a target mismatch is a refusal, never an empty document. ``principal`` is
        the one USE on the state is asked of; ``None``, the acting principal. A state that is gone is refused
        to a ``principal`` named with :class:`~tai42_contract.ownership.HeldNameGoneError`.
        """
        ...

    async def replace(
        self, state: str, subject: StateSubject, data: dict[str, Any], *, origin: WriteOrigin
    ) -> StateRecord:
        """Replace ``subject``'s whole document with ``data`` and return the new record."""
        ...

    async def merge(
        self, state: str, subject: StateSubject, patch: dict[str, Any], *, origin: WriteOrigin
    ) -> StateRecord:
        """Shallow top-level merge ``patch`` into ``subject``'s document and return the new record."""
        ...

    async def apply(
        self,
        state: str,
        subject: StateSubject,
        ops: list[dict[str, Any]],
        *,
        op_id: str | None,
        origin: WriteOrigin,
    ) -> ApplyResult:
        """Apply an op batch to ``subject``'s document under the effective schema.

        Refuses a whole-path write over a ``composing`` path
        (:class:`~tai42_contract.states.RegimeViolationError`) before the ledger insert,
        stamps ``_trace`` under a traced attachment, and records one ``state_writes`` row with
        the touched paths and the completed origin. A replayed ``op_id`` returns
        ``applied=False`` without re-writing; guarded ops land in ``skipped``.

        An ``op_id`` applies once per state and surviving subject: used on two states, or on two
        subjects, it applies on each. A fold carries the folded subject's keys to the survivor, so
        a repeat after it is still a repeat.
        """
        ...

    async def eval_template_jq(
        self, state: str, subject: StateSubject, name: str, params: dict[str, Any]
    ) -> TemplateJqResult:
        """Evaluate an ``input``-purpose ``template_jq`` program ``name`` for ``subject`` and return its value.

        The batch of one: :meth:`eval_template_jq_batch` with the single call ``(name, params)``,
        under the same rules and refusals.
        """
        ...

    async def eval_template_jq_batch(
        self, state: str, subject: StateSubject, calls: Sequence[TemplateJqCall]
    ) -> list[TemplateJqResult]:
        """Evaluate every ``input``-purpose ``template_jq`` call in ``calls`` for ``subject``, results in call order.

        One admission of ``subject`` on ``state``; one resolution of every call's ``name`` on one
        version snapshot of the state's attachments (unqualified → the declaring template;
        ``<template>.<name>`` → that template); one read of the subject's record — every program
        runs over that one read, each over its own attachment's subtree with its own ``args`` as
        the single ``$params`` object (every declared key present, a value may be null). An
        unknown name is a :class:`~tai42_contract.states.StateNotFoundError` naming the state and
        the program; an ambiguous unqualified name or an ``update``-purpose name is a
        :class:`~tai42_contract.states.ValueValidationError` naming the state and the program; a
        missing or undeclared ``args`` key, or an evaluation failure, is a
        :class:`~tai42_contract.states.ValueValidationError` naming the program, its template and
        the reason. A refused call refuses the whole batch. Empty ``calls`` returns ``[]``. A
        read; no write is recorded. The state's USE is asked once of each distinct ``principal`` of the calls.
        """
        ...

    async def apply_template_jq(
        self,
        state: str,
        subject: StateSubject,
        name: str,
        input_: Any,
        *,
        op_id: str | None,
        origin: WriteOrigin,
    ) -> TemplateJqApplyResult:
        """Apply an ``update``-purpose ``template_jq`` program ``name`` to ``subject``.

        Its jq maps the record subtree (its ``.``) with ``$input`` bound to a template-relative op
        batch, rebased under the attachment path and applied through the same chokepoint as
        :meth:`apply` — so regimes, the
        composing-shape guard, trace stamping and ``op_id`` idempotency, in :meth:`apply`'s scope,
        all hold. ``name`` resolves as for :meth:`eval_template_jq`. An unknown name is a
        :class:`~tai42_contract.states.StateNotFoundError`; an ambiguous unqualified name, an
        ``input``-purpose name, an evaluation failure or a wrong-shaped return is a
        :class:`~tai42_contract.states.ValueValidationError`.
        """
        ...

    async def apply_batch(self, writes: list[StateBatchWrite]) -> list[ApplyResult]:
        """Apply an ordered write set as ONE transaction, returning an :class:`ApplyResult` per item in order.

        Each :class:`~tai42_contract.states.StateBatchWrite` is dispatched by its shape — an
        ``ops`` batch through :meth:`apply`, a ``template_jq`` program through
        :meth:`apply_template_jq` (its outcome mapped onto the item's ``ApplyResult``) — over the
        SAME store transaction, so items on one subject read each other's uncommitted writes in
        order. Any item that raises rolls the WHOLE batch back and propagates loudly: no partial
        write survives. ``op_id`` idempotency holds per item, in the scope :meth:`apply`
        gives it (a replayed key returns ``applied=False`` without re-writing while its siblings
        land). The transaction's connection
        stays hidden behind this seam — a door passes only the write set, never threads a
        connection. An empty list is a no-op returning ``[]``. Each state's USE is asked once of each distinct
        ``principal`` of its items.
        """
        ...

    def open_unit(self) -> AbstractAsyncContextManager[StateUnit]:
        """Open a unit of work over the states facet, bound to the caller's scope for the ``async with`` block.

        Yields a :class:`~tai42_contract.states.StateUnit` the caller stages writes against; while
        the block is open the unit is the ambient unit every facet read of a staged subject is
        served from (read-your-writes within the scope, the store's committed document to every
        other scope). The caller ``commit``s or ``discard``s the unit; a unit left unresolved when
        the block exits (a clean exit or a raised exception) is discarded at teardown and the
        discard is logged.
        """
        ...

    async def save_staged(self) -> UnitCommitResult:
        """Save what the ambient unit of work has staged so far as one pending save; the unit stays open.

        For a run that pauses under a unit it does not own: its writes, and those staged before
        them, are durable and ordered before anything may act on the pause. The result names the
        save and the provisional results of its writes. The unit's deferred calls and what it holds
        for the reply stay with it until its commit.

        With no ambient unit, one already committed or discarded, or nothing staged, nothing is
        written and the result is empty; it asks nothing of a deployment without the states
        feature. A save that fails, a cancelled one included, raises its error and ends the unit:
        the staging is dropped, and every later use of the unit, this one included, raises
        :class:`~tai42_contract.states.StateUnitSaveFailedError`. Where a state of
        the staging was deleted since, that error is :class:`~tai42_contract.ownership.HeldNameGoneError`.
        """
        ...

    async def erase(self, state: str, subject: StateSubject, *, origin: WriteOrigin) -> None:
        """Erase ``subject``'s record, recording the write."""
        ...

    async def fold(
        self, state: str, subject: StateSubject, into: StateSubject, mode: str, *, origin: WriteOrigin
    ) -> dict[str, Any]:
        """Fold ``subject`` into ``into`` and return the report of the merge, not the merged document.

        The report is ``{"mode", "from", "into", "already", "flattened"}`` — the two subjects each as
        ``{"kind", "key"}``, whether the fold already stood, and the number of aliases moved onto
        the survivor — and, for a ``merge`` that did not already stand, ``merged_members``, the
        top-level members the survivor took. :meth:`read` answers the merged record. ``mode``
        decides how the documents combine. A self-fold, a cycle, a conflicting re-fold,
        or a merge whose result fails the schema raises
        :class:`~tai42_contract.states.SubjectFoldError`; a retried fold to the same target is a quiet no-op.
        """
        ...

    async def list_subjects(
        self, state: str, *, kind: str | None = None, limit: int | None = None, cursor: str | None = None
    ) -> dict[str, Any]:
        """A keyset page of subjects for ``state`` (optionally one ``kind``).

        ``{"subjects": [...], "next_cursor": <cursor|None>, "held": [...]}`` — served over committed
        records; ``held`` lists the saves held by a failed save or by a reply's outcome whose
        subjects show their last applied data (each a :class:`~tai42_contract.states.HeldPendingSave` dump).
        """
        ...

    async def search(
        self, state: str, filters: dict[str, Any], *, limit: int | None = None, cursor: str | None = None
    ) -> dict[str, Any]:
        """A keyset page of records whose document contains ``filters``.

        ``{"matches": [...], "next_cursor": <cursor|None>, "held": [...]}`` — ``held`` as for
        :meth:`list_subjects`.
        """
        ...

    async def validate_record(self, state: str, data: dict[str, Any]) -> RecordValidation:
        """Check ``data`` against ``state``'s effective schema exactly as a write would, without storing it.

        Returns a :class:`~tai42_contract.states.RecordValidation`: ``fits`` with EVERY reason it
        does not (ordered by JSON path), never only the first. A misfit is a returned answer, not a
        raise. A non-object ``data`` is a :class:`~tai42_contract.states.ValueValidationError`; an effective
        schema carrying an unresolvable ``$ref`` raises
        :class:`~tai42_contract.states.ValueValidationError` loudly.
        """
        ...

    async def check_records(
        self, state: str, *, kind: str | None = None, limit: int | None = None, cursor: str | None = None
    ) -> RecordCheckPage:
        """One keyset page of ``state``'s stored records checked against its current effective schema.

        Pages like :meth:`list_subjects` (optionally one ``kind``): ``checked`` is how many records
        the page read and ``items`` are ONLY those that do not fit, each with every reason. ``held``
        names the saves held by a failed save or by a reply's outcome whose subjects were skipped.
        """
        ...

    async def writes(
        self, state: str, subject: StateSubject, *, limit: int | None = None, cursor: str | None = None
    ) -> WritesPage:
        """One keyset page of the audit trail for ``subject``, newest first.

        The ``items`` (each a write with its completed origin and touched paths) plus the
        ``next_cursor`` that pages the trail like ``list_subjects``/``search`` page
        theirs (``None`` when the page is not full).
        """
        ...

    async def prune_expired(self) -> PruneResult:
        """Delete records past their state's retention and return the per-state deletion counts.

        A state's retention is its ``retention_days``, else the deployment's default; with neither, its records
        are kept forever.
        A record that a save not yet applied writes is kept; a parked save keeps none. ``held`` names the saves
        found held by a failed save or by a reply's outcome before the delete, except one the asking turn
        itself holds. Asks nothing.
        """
        ...

    # --- Ambient context (read-only; the doors deposit it, not consumers) ---
    def context(self) -> StateContext | None:
        """The ambient :class:`~tai42_contract.states.StateContext` the current door deposited.

        ``None`` outside a door, where a write is refused.
        """
        ...

    # --- Consumers ---
    def register_consumer_lister(self, kind: str, lister: ConsumerLister) -> None:
        """Register a lister for consumer ``kind`` (``hook`` / ``schedule`` / ``preset`` / a plugin's own).

        A plugin calls this through the ``tai42_app`` handle when its module loads;
        ``consumers`` unions every registered lister. Registering two listers for one
        kind raises loudly.
        """
        ...

    async def consumers(self, state: str) -> list[ReferenceHolder]:
        """Every holder of ``state`` — the union of every registered consumer lister's — for a reader of the state."""
        ...

    # --- Seeds ---
    def register_template_seed(self, doc: StateTemplateDocument) -> None:
        """Declare a platform template document the platform seeds at import time.

        A plugin calls this through the ``tai42_app`` handle when its module loads. The
        startup/reload seed applier creates it when absent and leaves a template already
        present untouched. Declaring two seeds under one name raises loudly.
        """
        ...

    # --- Attach validation ---
    def register_attach_validator(self, validator: AttachValidator) -> None:
        """Register a data-dependent attach validator.

        A plugin calls this through the ``tai42_app`` handle when its module loads. The
        validator receives the state name, the attachment's path, the template document, the
        attachment's declaration values, and the state's effective schema, and RAISES to refuse;
        it runs before every ``attach``, ``update_attachment_declarations`` and
        ``put_template(replace=True)`` write (a replace once per live attachment, at its own
        path), so a consumer's checks fire at the platform's declarations doors, the States page
        included.
        """
        ...

    def register_attach_reconciler(self, reconciler: AttachReconciler) -> None:
        """Register a pre-write attach reconciler.

        A plugin calls this through the ``tai42_app`` handle when its module loads. The
        reconciler receives a :class:`~tai42_contract.states.AttachReconcileContext` — the
        template, the operation, the attachment's path and effective parameters, the previous and
        new declarations, the attach options, and a record door bound to the state — inside every ``attach`` and
        ``update_attachment_declarations`` write, after the validators and before the write. It
        RAISES to refuse the attach (naming the records the new declarations orphan) or
        writes its record changes through the context's record door and returns, letting the
        attach commit with those writes.
        """
        ...
