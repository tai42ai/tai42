"""Resolving a state's ``template_jq`` programs, reading what they run over, and routing what they give.

This module resolves, reads and routes; what a program gives is the kit's
(:mod:`tai42_kit.states.template_jq`). An ``input`` program's value is returned; an ``update``
program's op batch, rebased under the attachment path, is applied through the same ``apply``
chokepoint as any delta.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from psycopg import AsyncConnection
from tai42_contract.states import TemplateJqReference
from tai42_contract.states.errors import StateNotFoundError, ValueValidationError
from tai42_contract.states.models import (
    CompletedOrigin,
    StateBatchWrite,
    StateSubject,
    StateTemplateDocument,
    TemplateJqApplyResult,
    TemplateJqCall,
    TemplateJqResult,
    WriteOrigin,
)
from tai42_kit.states.apply import validate_ops
from tai42_kit.states.template_jq import (
    BoundProgram,
    RecordData,
    derive_update_ops,
    evaluate_input_program,
    select_template_jq,
)
from tai42_kit.states.templates import effective_parameters
from tai42_kit.utils.data.jq_library_provider import bound_view

from tai42_skeleton.states.outbox.drain import drained
from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.catalog import StoredTemplate
from tai42_skeleton.states.service.gate import GatedEntries, absent_state
from tai42_skeleton.states.service.unit import current_state_unit
from tai42_skeleton.states.store.writes import DeclarationMovedError, DerivedOps


@dataclass(frozen=True, slots=True)
class ResolvedProgram:
    """A program as a state's attachment holds it: selected over the stored documents, which needs no render.

    ``parameters`` are the effective ones. The values in them and the ``declarations`` are the catalog entry's own, to
    be read and never changed.
    """

    document: StateTemplateDocument
    stored: StoredTemplate
    path: list[str]
    parameters: dict[str, Any]
    declarations: dict[str, Any]
    name: str

    @property
    def owner(self) -> str:
        """The template's owner, in whose view the program runs."""
        return self.stored.ownership.owner


class _TemplateJqMixin(_StatesServiceBase):
    async def resolve_template_jq(
        self,
        state: str,
        name: str,
        *,
        purpose: Literal["input", "update"],
        declared: Collection[str] = (),
    ) -> ResolvedProgram:
        """Resolve the ``template_jq`` reference ``name`` on ``state`` at its current declaration version.

        :meth:`resolve_template_jq_batch` for the one reference, raising its refusal.
        """
        ref = TemplateJqReference(state=state, name=name, purpose=purpose, declared=list(declared))
        (result,) = await self.resolve_template_jq_batch([ref])
        if isinstance(result, (StateNotFoundError, ValueValidationError)):
            raise result
        return result

    async def resolve_template_jq_batch(
        self, refs: Sequence[TemplateJqReference]
    ) -> list[ResolvedProgram | StateNotFoundError | ValueValidationError]:
        """Resolve every reference in ``refs``, each at its state's current declaration version.

        One statement reads every named state's version; each reference then resolves by
        :meth:`_resolve_template_jq`'s rules on that version's catalog snapshot. Returns one item per
        reference, in order: the resolved program, or the :class:`StateNotFoundError` /
        :class:`ValueValidationError` refusing it (an undeclared state is a :class:`StateNotFoundError`).
        """
        self._ensure_available()
        if not refs:
            return []
        versions = await self._store.declaration_versions(sorted({ref.state for ref in refs}))
        results: list[ResolvedProgram | StateNotFoundError | ValueValidationError] = []
        for ref in refs:
            version = versions.get(ref.state)
            if version is None:
                results.append(StateNotFoundError(f"no state declared as {ref.state!r}"))
                continue
            try:
                results.append(
                    await self._resolve_template_jq(
                        ref.state, version, ref.name, purpose=ref.purpose, declared=ref.declared
                    )
                )
            except (StateNotFoundError, ValueValidationError) as exc:
                results.append(exc)
        return results

    async def _resolve_template_jq(
        self,
        state: str,
        version: int,
        name: str,
        *,
        purpose: Literal["input", "update"],
        declared: Collection[str] = (),
    ) -> ResolvedProgram:
        """Resolve a ``template_jq`` program ``name`` across ``state``'s attachments at declaration ``version``.

        The candidates are the state's attached templates plus each ``declared`` template not attached
        on the state, taking part as if attached at ``[<template>]`` with no parameters or
        declarations given (a declared template that does not exist is a :class:`StateNotFoundError`);
        :func:`select_template_jq` picks the program by its rules over the stored template
        documents, so the selection renders no fragment.
        """
        entry = await self._catalog.catalog_entry_at(state, version)
        if entry is None:
            raise StateNotFoundError(f"no state declared as {state!r}")
        # Each candidate's document, stored template, path, and the parameters and declarations its attach gave.
        candidates: list[tuple[StateTemplateDocument, StoredTemplate, list[str], dict[str, Any], dict[str, Any]]] = [
            (
                StateTemplateDocument.model_validate(a.attached.body),
                a.attached,
                list(a.path),
                a.parameters,
                a.declarations,
            )
            for a in entry.attachments
            if a.attached is not None
        ]
        attached = {a.template for a in entry.attachments}
        for template_name in dict.fromkeys(declared):
            if template_name in attached:
                continue
            stored = await self._stored_template(template_name)
            if stored is None:
                raise StateNotFoundError(f"no template {template_name!r}")
            candidates.append((StateTemplateDocument.model_validate(stored.body), stored, [template_name], {}, {}))
        index, program_name = select_template_jq(
            state, name, purpose, [(c[0].name, dict(c[0].template_jq or {})) for c in candidates]
        )
        document, stored, path, parameters, declarations = candidates[index]
        return ResolvedProgram(
            document=document,
            stored=stored,
            path=path,
            parameters=effective_parameters(document, parameters),
            declarations=declarations,
            name=program_name,
        )

    async def _bound_program(self, resolved: ResolvedProgram) -> BoundProgram:
        """The resolved program rendered from the rendered-template cache and bound to its attachment.

        The validated template is read here, where the program is bound to run.
        """
        template = await self._template_at(resolved.document.name, resolved.stored)
        rendered = await self._rendered(template, resolved.stored)
        return BoundProgram(
            template=template.name,
            name=resolved.name,
            params=list(template.template_jq[resolved.name].params),
            body=rendered.bodies[resolved.name],
            prelude=rendered.sibling_prelude,
            path=resolved.path,
            parameters=resolved.parameters,
            declarations=resolved.declarations,
        )

    async def _record_data(
        self, state: str, subject: StateSubject, conn: AsyncConnection[Any] | None
    ) -> Mapping[str, Any] | None:
        """``subject``'s record document — a bound unit's projection when one is bound — or ``None`` with no record."""
        record = await self._projected_record_view(state, subject, conn=conn)
        return record["data"] if record is not None else None

    async def eval_template_jq(
        self,
        state: str,
        subject: StateSubject,
        name: str,
        args: dict[str, Any],
        *,
        conn: AsyncConnection[Any] | None = None,
    ) -> TemplateJqResult:
        """Evaluate an ``input``-purpose ``template_jq`` program ``name`` over ``subject``'s record.

        The batch of one: :meth:`eval_template_jq_batch` with the single call ``(name, args)``.
        """
        (result,) = await self.eval_template_jq_batch(state, subject, [TemplateJqCall(name=name, args=args)], conn=conn)
        return result

    async def eval_template_jq_batch(
        self,
        state: str,
        subject: StateSubject,
        calls: Sequence[TemplateJqCall],
        *,
        conn: AsyncConnection[Any] | None = None,
    ) -> list[TemplateJqResult]:
        """Evaluate every ``input``-purpose ``template_jq`` call in ``calls`` over ``subject``'s record, in call order.

        ``subject`` is admitted once; every name resolves on the one declaration version that
        admission read; the record — a bound unit's projection when one is bound — is read at most
        once, by the first program that reaches it, and every later program runs over that same
        document. Each program takes its call's ``args`` as the single ``$params`` object (every
        declared key present — a value may be null — and a missing or undeclared key is a loud
        refusal, raised before that program runs) and runs over its attachment's subtree with the
        attachment's ``$parameters``/``$declarations`` bound and the sibling ``tjq_<name>``
        input-program prelude, in the view of its template's owner. Read-only. Any refused call refuses the
        batch. The state's USE is asked of each distinct ``principal`` of the calls, and its templates' of its
        owner; with ``conn``, the caller's connection the record is read on, nothing is asked.
        """
        self._ensure_available()
        if not calls:
            return []
        if conn is None:
            scalars = await self._used_scalars(state, list(dict.fromkeys(call.principal for call in calls)))
            await self._validate_subject_admitted(scalars.subject_kinds, state, subject)
        else:
            scalars = await self._admit_subject(state, subject)
        programs: list[tuple[str, BoundProgram]] = []
        for call in calls:
            resolved = await self._resolve_template_jq(state, scalars.version, call.name, purpose="input")
            programs.append((resolved.owner, await self._bound_program(resolved)))
        record = _SharedRecordRead(lambda: self._record_data(state, subject, conn))
        results: list[TemplateJqResult] = []
        for call, (owner, program) in zip(calls, programs, strict=True):
            async with bound_view(owner):
                value = await evaluate_input_program(program, call.args, record.read)
            results.append(TemplateJqResult(name=call.name, value=value))
        return results

    async def _resolve_template_jq_ops(
        self,
        state: str,
        subject: StateSubject,
        name: str,
        input_: Any,
    ) -> list[dict[str, Any]]:
        """The op batch an ``update``-purpose ``template_jq`` program ``name`` authors for ``subject`` in a unit.

        Runs the program's jq over the record's attached subtree (its ``.``) — served from the bound
        unit's projection, else the committed store — with ``$input`` and the
        attachment's ``$parameters``/``$declarations`` bound and the sibling ``tjq_<name>``
        input-program prelude, and returns the template-relative op batch rebased under the
        attachment path, which the unit projects. When the program
        DECLARES ``params`` they are the contract for its ``.input`` object: ``input`` must be an
        object carrying exactly those keys (a value may be null) — a missing or undeclared key is a
        loud :class:`ValueValidationError`; a program that declares none accepts any ``input``. An
        ``input``-purpose name, or a jq that does not return an op batch, is a
        :class:`ValueValidationError`.
        """
        version = (await self._admit_subject(state, subject)).version
        resolved = await self._resolve_template_jq(state, version, name, purpose="update")
        program = await self._bound_program(resolved)
        async with bound_view(resolved.owner):
            return await derive_update_ops(program, input_, lambda: self._record_data(state, subject, None))

    async def apply_template_jq(
        self,
        state: str,
        subject: StateSubject,
        name: str,
        input_: Any,
        *,
        op_id: str | None,
        origin: WriteOrigin,
        conn: AsyncConnection[Any] | None = None,
    ) -> TemplateJqApplyResult:
        """Apply an ``update``-purpose ``template_jq`` program ``name`` to ``subject``.

        Its jq runs over the record's attached subtree (its ``.``) with the adapter's ``input``
        bound as ``$input`` and the attachment's ``$parameters``/``$declarations`` bound and the
        sibling ``tjq_<name>`` input-program prelude, returning a template-relative op batch
        rebased under the attachment path and applied through the SAME ``apply`` chokepoint as
        a delta — so regimes, the composing-shape guard, retention, trace stamping and
        ``op_id`` idempotency all hold identically. The jq reads the record under the lock its ops are
        written under, and does not run for a repeated ``op_id``. When the program DECLARES ``params`` they
        are the contract for its ``.input`` object: ``input`` must be an object carrying
        exactly those keys (a value may be null) — a missing or undeclared key is a loud
        :class:`ValueValidationError`; a program that declares none accepts any ``input``. An
        ``input``-purpose name, or a jq that does not return an op batch, is a
        :class:`ValueValidationError`.
        """
        self._ensure_available()
        unit = current_state_unit() if conn is None else None
        if unit is not None:
            # Staged as the program, which the unit runs over its projection as it stages, and the save runs again over
            # the record a moved base leaves.
            write = StateBatchWrite(
                state=state, subject=subject, template_jq=name, input=input_, op_id=op_id, origin=origin
            )
            [applied] = await unit.stage([write])
            return TemplateJqApplyResult(
                name=name, applied=applied.applied, data=applied.data, seq=applied.seq, skipped=applied.skipped
            )
        completed = self._complete_origin(origin)
        if conn is not None:
            return await self._apply_template_jq_completed(
                state, subject, name, input_, op_id=op_id, origin=completed, conn=conn
            )
        # A pending save met by the write lands first, and the program runs again over it.
        return await drained(
            self,
            lambda: self._apply_template_jq_completed(
                state, subject, name, input_, op_id=op_id, origin=completed, entries=GatedEntries(self._catalog)
            ),
        )

    async def _apply_template_jq_completed(
        self,
        state: str,
        subject: StateSubject,
        name: str,
        input_: Any,
        *,
        op_id: str | None,
        origin: CompletedOrigin,
        conn: AsyncConnection[Any] | None = None,
        validate: bool = True,
        admit_erasing: bool = False,
        entries: GatedEntries | None = None,
    ) -> TemplateJqApplyResult:
        """The program run over the record its write holds locked, and its ops applied, under a completed origin.

        The program is resolved and bound before the write's transaction; where the declaration moved
        since, it is resolved again at the new version.

        ``validate=False`` leaves the whole-document check to the caller; ``admit_erasing`` (the outbox
        replay's) admits a person under its erase mark at both of the write's admissions. ``entries`` asks the
        writer, before anything of the program is read; ``None``, a platform write, asks nothing. The program
        runs in the view of its template's owner.
        """
        while True:
            scalars = await self._store.declaration_scalars(state, conn=conn)
            if scalars is None:
                if entries is not None:
                    raise absent_state(state, entries.principal)
                raise StateNotFoundError(f"no state declared as {state!r}")
            version, subject_kinds = scalars.version, scalars.subject_kinds
            if entries is not None and (entry := await self._catalog.catalog_entry_at(state, version)) is not None:
                await entries.ask(state, entry)
            await self._validate_subject_admitted(subject_kinds, state, subject, admit_erasing=admit_erasing)
            resolved = await self._resolve_template_jq(state, version, name, purpose="update")
            program = await self._bound_program(resolved)
            try:
                async with bound_view(resolved.owner):
                    applied = await self._apply_completed(
                        state,
                        subject,
                        _derived_ops(program, version, input_),
                        op_id=op_id,
                        origin=origin,
                        conn=conn,
                        validate=validate,
                        admit_erasing=admit_erasing,
                        entries=entries,
                    )
            except DeclarationMovedError:
                continue
            return TemplateJqApplyResult(
                name=name, applied=applied.applied, data=applied.data, seq=applied.seq, skipped=applied.skipped
            )


def _derived_ops(program: BoundProgram, version: int, input_: Any) -> DerivedOps:
    """The ops ``program``, resolved at declaration ``version``, authors for ``input_`` over the locked document."""

    async def derive(document: dict[str, Any] | None) -> list[dict[str, Any]]:
        async def record() -> dict[str, Any] | None:
            return document

        ops = await derive_update_ops(program, input_, record)
        validate_ops(ops)
        return ops

    return DerivedOps(version=version, derive=derive)


class _SharedRecordRead:
    """One record read shared by every program of a batch: the first caller reads, every later one reuses it."""

    __slots__ = ("_data", "_fetch", "_read")

    def __init__(self, fetch: RecordData) -> None:
        self._fetch = fetch
        self._read = False
        self._data: Mapping[str, Any] | None = None

    async def read(self) -> Mapping[str, Any] | None:
        """The record document, fetched on the first call only."""
        if not self._read:
            self._data = await self._fetch()
            self._read = True
        return self._data
