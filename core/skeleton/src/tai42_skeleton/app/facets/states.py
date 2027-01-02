"""The ``app.states`` facade."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.states import ResolvedTemplateJq
from tai42_contract.states.errors import StateNotFoundError, ValueValidationError

from tai42_skeleton.states.template_install import install_template, uninstall_template

from .base import _Facet

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence
    from contextlib import AbstractAsyncContextManager
    from typing import Any, Literal

    from tai42_contract.jq_library import FunctionText
    from tai42_contract.ownership import PrincipalId
    from tai42_contract.states import (
        ApplyResult,
        AttachBody,
        AttachReconciler,
        AttachValidator,
        ConsumerLister,
        HeldPendingSave,
        PruneResult,
        RecordCheckPage,
        RecordValidation,
        RenderedAttachment,
        RenderedStateTemplate,
        StateAttached,
        StateBatchWrite,
        StateContext,
        StateDeclaration,
        StateDeclarationSaved,
        StateDetached,
        StateMigration,
        StateMigrationEntry,
        StateRecord,
        StateSubject,
        StateTemplateDocument,
        StateTemplateSaved,
        TemplateJqApplyResult,
        TemplateJqCall,
        TemplateJqReference,
        TemplateJqResult,
        UnitCommitResult,
        WriteOrigin,
        WritesPage,
    )
    from tai42_contract.states.ownership import StateOwnership, StateTemplateOwnership
    from tai42_contract.tools import ReferenceHolder

    from tai42_skeleton.states.outbox.models import OutboxRow, PendingSavesFilter
    from tai42_skeleton.states.service.pending_saves import RetryOutcome
    from tai42_skeleton.states.service.template_jq import ResolvedProgram
    from tai42_skeleton.states.service.templates import OwnedTemplate
    from tai42_skeleton.states.service.unit import _StateUnit
    from tai42_skeleton.states.store.restore import RestoreOutcome


class StatesFacet(_Facet):
    """``app.states`` — the subject-keyed state store namespace (``AppStates``).

    The door-agnostic record substrate every door and tool reads and writes a subject's document
    through, plus the template/attach lifecycle and the consumer/seed/attach-validator seams.
    Forwards to the app's shared :class:`~tai42_skeleton.states.service.service.StatesService` and its
    registries; the write chokepoint completes provenance and the gate refuses 501 while the
    store is unbound.
    """

    # -- declarations --
    async def list_declarations(self) -> list[StateDeclaration]:
        """List the state declarations the acting principal reads."""
        return await self._app._states_service.declarations_in_reach()

    async def served_declarations(self) -> list[dict[str, Any]]:
        """The state declarations the acting principal reads, each with its ownership fields.

        Skeleton-only (the ``GET /api/states`` list), off the ``AppStates`` protocol, as
        :meth:`served_declaration` is.
        """
        return await self._app._states_service.served_declarations()

    async def ownership_of_state(self, name: str) -> StateOwnership:
        """The ownership of the state ``name``, whoever asks; an undeclared one is refused as one out of reach.

        Skeleton-only (the owner's share), off the ``AppStates`` protocol.
        """
        return await self._app._states_service.ownership_of_state(name)

    async def get_declaration(self, name: str) -> StateDeclaration:
        """The state declaration named ``name``; refuses one out of reach as one that does not exist."""
        return await self._app._states_service.get_declaration(name)

    async def served_declaration(self, name: str) -> dict[str, Any]:
        """The composed declaration read the ``GET /api/states/{name}`` route serves.

        Carries base ``schema``, composed ``effective_schema``, ``subject_kinds``,
        ``default_subject_kind``, the state's ``attachments``, computed ``regimes`` and its ownership fields.
        Skeleton-only (the HTTP composed view), so it is off the ``AppStates`` protocol — a
        consumer reads the typed :meth:`get_declaration` + :meth:`list_attachments` — the
        ``target_validator`` precedent.
        """
        return await self._app._states_service.served_declaration(name)

    async def put_declaration(
        self, decl: StateDeclaration, *, migration: StateMigration | None = None, origin: WriteOrigin | None = None
    ) -> StateDeclarationSaved:
        """Register or replace ``decl``, rewriting the stored documents through ``migration`` when one is given."""
        return await self._app._states_service.put_declaration(decl, migration=migration, origin=origin)

    async def assert_usable(self, states: Iterable[str]) -> None:
        """Assert the acting principal may use each of ``states``, as the save of a binding naming them does."""
        await self._app._states_service.assert_states_usable(states)

    async def assert_templates_usable(self, state: str, templates: Collection[str]) -> None:
        """Assert the owner of ``state`` may use each of ``templates`` attached on it, whoever asks."""
        await self._app._states_service.assert_templates_usable(state, templates)

    async def list_migrations(self, name: str) -> list[StateMigrationEntry]:
        """The migrations applied to the state named ``name``, newest first.

        Skeleton-only (the ``GET /api/states/{name}/migrations`` read), so it is off the
        ``AppStates`` protocol, as :meth:`served_declaration` is.
        """
        return await self._app._states_service.list_migrations(name)

    async def delete_declaration(self, name: str) -> None:
        """Remove the state declaration named ``name``."""
        return await self._app._states_service.delete_declaration(name)

    async def stats(self, name: str) -> dict[str, Any]:
        """Record counts and storage stats for the state named ``name``."""
        return await self._app._states_service.stats(name)

    # -- templates --
    async def list_templates(self) -> list[StateTemplateDocument]:
        """List the stored state-template documents the acting principal reads."""
        return await self._app._states_service.templates_in_reach()

    async def list_templates_catalog(self) -> list[dict[str, Any]]:
        """The template-catalog projection the ``GET /api/state-templates`` list route serves.

        Each stored document in the acting principal's reach plus ``attached_to_own`` and ``attached_to_others`` (the
        number of the principal's states and of others' states it is attached on), ``delete_refusal`` (why the
        principal's delete of it is refused: it is not theirs, or it is attached; else ``None``), ``shipped_default``
        (whether it is an unedited shipped default) and its ownership fields.
        Skeleton-only (the HTTP catalog view), so it is off the ``AppStates`` protocol — a consumer reads the typed
        :meth:`list_templates` — the ``served_declaration`` precedent.
        """
        return await self._app._states_service.list_templates_catalog()

    async def get_template(self, name: str) -> StateTemplateDocument:
        """The state-template document named ``name``; refuses one out of reach as one that does not exist."""
        return await self._app._states_service.get_template(name)

    async def owned_template(self, name: str) -> OwnedTemplate:
        """The template ``name`` with its ownership and its jq file as typed; refused as :meth:`get_template` is.

        Skeleton-only (the ``GET /api/state-templates/{name}`` read), off the ``AppStates`` protocol.
        """
        return await self._app._states_service.owned_template(name)

    async def ownership_of_template(self, name: str) -> StateTemplateOwnership:
        """The ownership of the template ``name``, whoever asks; an absent one is refused as one out of reach.

        Skeleton-only (the owner's share), off the ``AppStates`` protocol.
        """
        return await self._app._states_service.ownership_of_template(name)

    async def put_template(
        self,
        doc: StateTemplateDocument,
        *,
        replace: bool,
        jq: str | None = None,
        migration: StateMigration | None = None,
        origin: WriteOrigin | None = None,
    ) -> StateTemplateSaved:
        """Store ``doc`` with ``jq`` as its jq file and return it; ``replace`` overwrites a template of the same name.

        The one write path of a template document: the jq file is a checked jq library write
        (:func:`~tai42_skeleton.states.template_install.install_template`). ``migration`` rewrites the stored
        documents of every state the template is attached to. The template is held for its owner's write.
        """
        service = self._app._states_service
        async with service.template_write_held(doc.name):
            return await install_template(service, doc, jq, replace=replace, migration=migration, origin=origin)

    async def delete_template(self, name: str) -> None:
        """Remove the state-template document named ``name`` and its jq file.

        The one delete path of a template document
        (:func:`~tai42_skeleton.states.template_install.uninstall_template`). The template is held for its
        owner's delete.
        """
        service = self._app._states_service
        async with service.template_delete_held(name):
            await uninstall_template(service, name)

    async def get_rendered_template(self, name: str) -> RenderedStateTemplate | None:
        """The stored template ``name`` rendered (every body as jq text, input programs ordered), or ``None``."""
        return await self._app._states_service.get_rendered_template(name)

    async def rendered_attachments(self, state: str) -> list[RenderedAttachment]:
        """Every attachment on ``state`` with its rendered template; refuses an undeclared state."""
        return await self._app._states_service.rendered_attachments(state)

    async def render_template(self, doc: StateTemplateDocument) -> RenderedStateTemplate:
        """Render a candidate template document that is not stored (``version`` ``"candidate"``)."""
        return await self._app._states_service.render_template(doc)

    # -- resolution --
    async def resolve_template_jq(
        self,
        state: str,
        name: str,
        *,
        purpose: Literal["input", "update"],
        declared: Collection[str] = (),
    ) -> ResolvedTemplateJq:
        """Resolve the ``template_jq`` reference ``name`` on ``state`` for a ``purpose`` call.

        ``declared`` templates not attached yet take part as if attached at ``[<template>]``.
        """
        program = await self._app._states_service.resolve_template_jq(state, name, purpose=purpose, declared=declared)
        return _served_resolution(program, purpose)

    async def resolve_template_jq_batch(
        self, refs: Sequence[TemplateJqReference]
    ) -> list[ResolvedTemplateJq | StateNotFoundError | ValueValidationError]:
        """Resolve every reference in ``refs`` in one call: each item its resolution or the refusal for it."""
        results = await self._app._states_service.resolve_template_jq_batch(refs)
        return [
            result
            if isinstance(result, (StateNotFoundError, ValueValidationError))
            else _served_resolution(result, ref.purpose)
            for ref, result in zip(refs, results, strict=True)
        ]

    async def resolve_subject(
        self, state: str, ref: str | Mapping[str, Any] | None, *, principal: PrincipalId | None = None
    ) -> StateSubject:
        """Resolve the subject reference ``ref`` for ``state``: a full mapping, ``{kind, key}``, a key or ``None``."""
        return await self._app._states_service.resolve_subject(state, ref, principal=principal)

    # -- attachments --
    async def list_attachments(self, state: str | None = None, *, template: str | None = None) -> list[dict[str, Any]]:
        """List template attachments, optionally filtered by ``state`` and/or ``template``; asks nothing."""
        return await self._app._states_service.list_attachments(state, template=template)

    async def served_attachments(self, state: str, *, template: str | None = None) -> list[dict[str, Any]]:
        """The attachments of ``state``, or its one of ``template``, once the state's READ is asked.

        Skeleton-only (the ``GET /api/states/{name}/attachments`` reads), off the ``AppStates`` protocol, as
        :meth:`served_declaration` is.
        """
        return await self._app._states_service.served_attachments(state, template=template)

    async def attach(
        self,
        state: str,
        template: str,
        body: AttachBody,
        *,
        origin: WriteOrigin | None = None,
    ) -> StateAttached:
        """Attach ``template`` to ``state`` with ``body``; ``origin`` completes each migrated record's ledger row.

        The answer names the saves held by a failed save or by a reply's outcome the validators and reconcilers
        read past.
        """
        return await self._app._states_service.attach(state, template, body, origin=origin)

    async def check_attach(self, state: str, template: str, body: AttachBody) -> None:
        """Admit the attach ``attach`` would perform, without writing; raises its refusal."""
        await self._app._states_service.check_attach(state, template, body)

    async def functions_of_attach(self, state: str, template: str, body: AttachBody) -> list[FunctionText]:
        """The jq library functions ``attach`` would make, without writing; raises the refusals it decides them by."""
        return await self._app._states_service.functions_of_attach(state, template, body)

    async def update_attachment_declarations(
        self,
        state: str,
        template: str,
        declarations: dict[str, Any],
        *,
        options: dict[str, Any] | None = None,
    ) -> list[HeldPendingSave]:
        """Update the per-template ``declarations`` of ``template``'s attachment on ``state``.

        Returns the saves held by a failed save or by a reply's outcome the validators and reconcilers read past.
        """
        return await self._app._states_service.update_attachment_declarations(
            state, template, declarations, options=options
        )

    async def detach(
        self,
        state: str,
        template: str,
        *,
        migration: StateMigration | None = None,
        origin: WriteOrigin | None = None,
    ) -> StateDetached:
        """Remove ``template`` from ``state``, rewriting the stored documents through a given ``migration``."""
        return await self._app._states_service.detach(state, template, migration=migration, origin=origin)

    async def take_back_attachment(self, state: str, template: str) -> None:
        """Remove an attachment the calling save made and did not complete; refused once a record holds data there."""
        await self._app._states_service.take_back_attachment(state, template)

    # -- backup restore --
    def attachments_lock(self) -> AbstractAsyncContextManager[None]:
        """Hold the fleet-wide attachments lock for the body; a nested hold in the same task is a no-op.

        Skeleton-only (a door binding's save region), off the ``AppStates`` protocol.
        """
        return self._app._states_service.attachments_lock()

    async def drain_pending_saves(
        self, state: str, *, held: Literal["raise", "skip", "count"], scan: str
    ) -> list[HeldPendingSave]:
        """Apply ``state``'s pending saves first; a held save is raised on, skipped or counted.

        Skeleton-only (the backup section's export/restore and other whole-state scans), off the
        ``AppStates`` protocol.
        """
        return await self._app._states_service.drain_pending_saves(state, held=held, scan=scan)

    async def drain_saves_for_erase(
        self, target_kind: str, target_name: str, subjects: Sequence[tuple[str, str]]
    ) -> list[str]:
        """Finish the pending saves on the ``(kind, key)`` subjects an erase under one target clears.

        The lines naming the saves that cannot finish. Skeleton-only (the conversation reset's
        forget), off the ``AppStates`` protocol.
        """
        return await self._app._states_service.drain_saves_for_erase(target_kind, target_name, subjects)

    async def settle_person_writes(self, target_kind: str, target_name: str, person_id: str) -> None:
        """Wait out every write on a ``person`` subject that took its person gate before this call.

        Skeleton-only (the conversation person erase, after its erase mark), off the ``AppStates``
        protocol.
        """
        await self._app._states_service.settle_person_writes(target_kind, target_name, person_id)

    # -- pending saves (skeleton-only operator doors, off the ``AppStates`` protocol) --
    async def list_pending_saves(
        self, *, status: PendingSavesFilter | None, limit: int, before: int | None
    ) -> tuple[list[OutboxRow], dict[str, int]]:
        """One page of outstanding pending saves and the row counts per status."""
        return await self._app._states_service.list_pending_saves(status=status, limit=limit, before=before)

    async def get_pending_save(self, row_id: int) -> OutboxRow | None:
        """The outstanding pending save ``row_id``, or ``None``."""
        return await self._app._states_service.get_pending_save(row_id)

    async def retry_pending_save(self, row_id: int) -> RetryOutcome:
        """Requeue the failed save ``row_id`` and apply its records; the save as it stands after."""
        return await self._app._states_service.retry_pending_save(row_id)

    async def discard_pending_save(self, row_id: int, *, principal: str | None) -> OutboxRow | None:
        """Drop the failed save, or the one awaiting its reply's outcome, ``row_id`` for good; ``None`` when neither."""
        return await self._app._states_service.discard_pending_save(row_id, principal=principal)

    async def restore_configuration(self, payload: dict[str, Any], report: dict[str, Any], *, overwrite: bool) -> None:
        """The backup section's restore of its configuration rows; off the ``AppStates`` protocol.

        :func:`~tai42_skeleton.states.configuration_restore.restore_configuration`, tallying ``report``.
        """
        from tai42_skeleton.states.configuration_restore import restore_configuration

        await restore_configuration(self._app._states_service, payload, report, overwrite=overwrite)

    async def restore_aliases(
        self, state: str, rows: Sequence[dict[str, Any]], *, origin: WriteOrigin, overwrite: bool
    ) -> RestoreOutcome:
        """The backup section's alias-restore path; off the ``AppStates`` protocol.

        The ``restore_records`` precedent. The outcome counts the rows left untouched and names each refused.
        """
        return await self._app._states_service.restore_aliases(state, rows, origin=origin, overwrite=overwrite)

    async def restore_records(
        self, state: str, rows: Sequence[dict[str, Any]], *, origin: WriteOrigin, overwrite: bool
    ) -> RestoreOutcome:
        """The backup section's record-restore path; off the ``AppStates`` protocol.

        A consumer writes records through :meth:`replace` / :meth:`merge` / :meth:`apply` — the
        ``served_declaration`` precedent. The outcome counts the rows left untouched and names each refused.
        """
        return await self._app._states_service.restore_records(state, rows, origin=origin, overwrite=overwrite)

    # -- records --
    async def read(
        self, state: str, subject: StateSubject, *, principal: PrincipalId | None = None
    ) -> StateRecord | None:
        """The stored record for ``subject`` under ``state``, or ``None`` when absent."""
        return await self._app._states_service.read(state, subject, principal=principal)

    async def replace(
        self, state: str, subject: StateSubject, data: dict[str, Any], *, origin: WriteOrigin
    ) -> StateRecord:
        """Replace ``subject``'s document under ``state`` with ``data`` and return the new record."""
        return await self._app._states_service.replace(state, subject, data, origin=origin)

    async def merge(
        self, state: str, subject: StateSubject, patch: dict[str, Any], *, origin: WriteOrigin
    ) -> StateRecord:
        """Merge ``patch`` into ``subject``'s document under ``state`` and return the new record."""
        return await self._app._states_service.merge(state, subject, patch, origin=origin)

    async def apply(
        self,
        state: str,
        subject: StateSubject,
        ops: list[dict[str, Any]],
        *,
        op_id: str | None,
        origin: WriteOrigin,
    ) -> ApplyResult:
        """Apply ``ops`` to ``subject``'s document under ``state``; ``op_id`` makes the write idempotent."""
        return await self._app._states_service.apply(state, subject, ops, op_id=op_id, origin=origin)

    async def apply_batch(self, writes: list[StateBatchWrite]) -> list[ApplyResult]:
        """Apply an ordered write set as ONE transaction, returning an :class:`ApplyResult` per item in order.

        A failed item rolls the whole batch back; ``op_id`` idempotency holds per item and the
        transaction's connection stays hidden behind this seam.
        """
        return await self._app._states_service.apply_batch(writes)

    async def eval_template_jq(
        self, state: str, subject: StateSubject, name: str, params: dict[str, Any]
    ) -> TemplateJqResult:
        """Evaluate template ``name``'s jq program against ``subject`` under ``state`` without writing."""
        return await self._app._states_service.eval_template_jq(state, subject, name, params)

    async def eval_template_jq_batch(
        self, state: str, subject: StateSubject, calls: Sequence[TemplateJqCall]
    ) -> list[TemplateJqResult]:
        """Evaluate every input program call in ``calls`` against ``subject`` under ``state`` in one pass, in order."""
        return await self._app._states_service.eval_template_jq_batch(state, subject, calls)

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
        """Apply template ``name``'s jq program to ``subject`` under ``state`` and persist the result."""
        return await self._app._states_service.apply_template_jq(
            state, subject, name, input_, op_id=op_id, origin=origin
        )

    async def enqueue_batch(
        self, items: Sequence[StateBatchWrite], *, on_outcome: Sequence[StateBatchWrite] = ()
    ) -> UnitCommitResult:
        """Stage ``items`` into a fresh bound unit and enqueue them as one pending save.

        ``on_outcome`` is held for the turn's reply. The door binding's write set outside any unit.
        Skeleton-only, off the ``AppStates`` protocol.
        """
        return await self._app._states_service.enqueue_batch(items, on_outcome=on_outcome)

    async def write_set_recorded(self, set_key: str) -> bool:
        """Whether the write set ``set_key`` names is recorded, as written or as closed.

        Skeleton-only, off the ``AppStates`` protocol.
        """
        return await self._app._states_service.write_set_recorded(set_key)

    async def record_write_set(self, set_key: str) -> None:
        """Close the write set ``set_key`` names: no later commit under the key writes anything.

        Skeleton-only, off the ``AppStates`` protocol.
        """
        await self._app._states_service.record_write_set(set_key)

    def open_unit(self) -> AbstractAsyncContextManager[_StateUnit]:
        """Open a unit of work over the states facet, bound to the caller's scope for the ``async with`` block.

        The caller stages writes (and deferred calls) against the yielded unit and reads its own
        staged writes back; ``commit`` writes them as one pending save that is applied after the
        caller returns, ``discard`` drops them, and a unit left unresolved when the block exits is
        discarded at teardown.
        """
        return self._app._states_service.open_unit()

    async def save_staged(self) -> UnitCommitResult:
        """Save what the ambient unit has staged so far as one pending save; the unit stays open.

        Nothing is written, and the result is empty, with no ambient unit, a committed or discarded one, or nothing
        staged. A save that fails ends the unit.
        """
        return await self._app._states_service.save_staged()

    async def erase(self, state: str, subject: StateSubject, *, origin: WriteOrigin) -> None:
        """Erase ``subject``'s document under ``state``."""
        return await self._app._states_service.erase(state, subject, origin=origin)

    async def clear_subject(self, target_kind: str, target_name: str, subject_kind: str, subject_key: str) -> int:
        """Erase a subject's documents across EVERY state in one transaction; records erased.

        The cross-state RTBF forget: every ``state_records`` row for the subject under every
        state dies with its aliases, each erased state audited. Internal — no HTTP route; a
        consumer that forgets a subject whole (the conversation reset) reaches it here. Skeleton
        -only, off the ``AppStates`` protocol.
        """
        return await self._app._states_service.clear_subject(target_kind, target_name, subject_kind, subject_key)

    async def fold(
        self, state: str, subject: StateSubject, into: StateSubject, mode: str, *, origin: WriteOrigin
    ) -> dict[str, Any]:
        """Fold ``subject`` into ``into`` under ``state`` using ``mode`` and return the fold outcome."""
        return await self._app._states_service.fold(state, subject, into, mode, origin=origin)

    async def list_subjects(
        self, state: str, *, kind: str | None = None, limit: int | None = None, cursor: str | None = None
    ) -> dict[str, Any]:
        """Page the subjects holding a document under ``state``, optionally filtered by ``kind``."""
        return await self._app._states_service.list_subjects(state, kind=kind, limit=limit, cursor=cursor)

    async def search(
        self, state: str, filters: dict[str, Any], *, limit: int | None = None, cursor: str | None = None
    ) -> dict[str, Any]:
        """Page the documents under ``state`` matching ``filters``."""
        return await self._app._states_service.search(state, filters, limit=limit, cursor=cursor)

    async def validate_record(self, state: str, data: dict[str, Any]) -> RecordValidation:
        """Check ``data`` against ``state``'s effective schema as a write would; the fit and every misfit reason."""
        return await self._app._states_service.validate_record(state, data)

    async def check_records(
        self, state: str, *, kind: str | None = None, limit: int | None = None, cursor: str | None = None
    ) -> RecordCheckPage:
        """Page ``state``'s stored records checked against its effective schema; the misfits and the checked count."""
        return await self._app._states_service.check_records(state, kind=kind, limit=limit, cursor=cursor)

    async def writes(
        self, state: str, subject: StateSubject, *, limit: int | None = None, cursor: str | None = None
    ) -> WritesPage:
        """Page the write history for ``subject`` under ``state``."""
        return await self._app._states_service.writes(state, subject, limit=limit, cursor=cursor)

    async def prune_expired(self) -> PruneResult:
        """Delete every expired record; the per-state removal counts and the held saves skipped."""
        return await self._app._states_service.prune_expired()

    # -- context --
    def context(self) -> StateContext | None:
        """The active state context, or ``None`` when none is bound."""
        return self._app._states_service.context()

    # -- consumers --
    def register_consumer_lister(self, kind: str, lister: ConsumerLister) -> None:
        """Register ``lister`` as the answer for the state holders of ``kind``."""
        return self._app._states_service.register_consumer_lister(kind, lister)

    async def consumers(self, state: str) -> list[ReferenceHolder]:
        """Every holder of the state named ``state``, once its READ is asked."""
        return await self._app._states_service.consumers(state)

    # -- seeds --
    def register_template_seed(self, doc: StateTemplateDocument) -> None:
        """Register ``doc`` as a shipped template seed."""
        return self._app._states_service.register_template_seed(doc)

    # -- attach validation --
    def register_attach_validator(self, validator: AttachValidator) -> None:
        """Register ``validator`` to gate future attachments."""
        return self._app._states_service.register_attach_validator(validator)

    def register_attach_reconciler(self, reconciler: AttachReconciler) -> None:
        """Register ``reconciler`` to run when an attachment changes."""
        return self._app._states_service.register_attach_reconciler(reconciler)


def _served_resolution(program: ResolvedProgram, purpose: Literal["input", "update"]) -> ResolvedTemplateJq:
    """The served model of a resolved ``template_jq`` program."""
    document = program.document
    params = dict(document.template_jq or {})[program.name].params
    return ResolvedTemplateJq(
        template=document.name, program=program.name, purpose=purpose, params=list(params), path=program.path
    )
