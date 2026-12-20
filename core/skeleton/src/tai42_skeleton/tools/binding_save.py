"""A door binding is saved as a region.

The binding is validated without writing (the same validation the dry run performs), its absent
declared templates are attached under its holder's scope, the door writes its definition, and the
attachments are kept only if the write completes — otherwise the region takes back what it attached
and re-raises. An attachment a record gained a value under meanwhile is not taken back: it stays, and
the region raises :class:`BindingSaveUndoError`. One fleet-wide lock serializes regions, so the stored
bindings a save is judged against cannot change between its admission and its write.

A backup restore's region attaches nothing: its binding's templates must already be attached, and
the stored files its slots name are asked of the records, as a restore is no principal's use of them.

A region spans one commit of its writer: every binding admitted into it is judged as if every other
one will be stored, so a writer that commits per definition opens a region per definition, and a
writer that commits a whole import at once opens one region for the import. A restore attaches
nothing, so no admission of it judges another's, and it may hold one region over every row it writes.

The caller of a definition door may hold no access to the states a binding names, so what leaves a
region about a state's stored data names the state and the template alone; the state's own doors
tell the rest.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from typing import TYPE_CHECKING, Final, Protocol

from tai42_contract.states import (
    OUTCOME_STATUS_KEY,
    AttachBody,
    ResolvedTemplateJq,
    StateAttach,
    StateBinding,
    TemplateJqReference,
    outcome_input_params,
    outcome_program_refusal,
)
from tai42_contract.states.errors import (
    AttachConflictError,
    DeclarationInUseError,
    InvalidPathError,
    RegimeViolationError,
    SchemaNarrowsError,
    SchemaValidationError,
    StateNotFoundError,
    StatePendingSaveTimeoutError,
    StatesError,
    SubjectRefusedError,
    TemplateValidationError,
    ValueValidationError,
)
from tai42_kit.utils.data.jq_util import compile_check

from tai42_skeleton.storage.references import assert_templates_recorded, assert_templates_usable
from tai42_skeleton.template.stored_names import reads_stored_text
from tai42_skeleton.template.stored_refs import binding_template_refs
from tai42_skeleton.tools.programs_attach_guard import (
    BindingHolder,
    custom_slots,
    programs_custom_slot_refusal,
    region_bindings_scope,
    saving_holder_scope,
)
from tai42_skeleton.tools.state_binding import render_slot

if TYPE_CHECKING:
    from tai42_contract.states import StateUpdate
    from tai42_contract.template import TemplatedText

    from tai42_skeleton.app.server import TaiMCP

logger = logging.getLogger(__name__)


class BindingRegion(Protocol):
    """A one-binding save region a writer holds around its write: :func:`saved_binding` or :func:`restored_binding`."""

    def __call__(
        self, app: TaiMCP, binding: StateBinding, *, holder: BindingHolder | None
    ) -> AbstractAsyncContextManager[None]:
        """Admit ``binding`` for ``holder`` and hold the region for the body."""
        ...


# The store errors that refuse a binding's own content. Matched by exact type: a subclass or any other
# StatesError (a store fault, an unbound store, an undo that failed) is not a refusal and propagates.
BINDING_REFUSALS: Final[frozenset[type[StatesError]]] = frozenset(
    {
        SubjectRefusedError,
        SchemaValidationError,
        InvalidPathError,
        ValueValidationError,
        RegimeViolationError,
        TemplateValidationError,
        StateNotFoundError,
        AttachConflictError,
        SchemaNarrowsError,
        DeclarationInUseError,
    }
)


# One named ``template_jq`` reference's answer from the batch resolver: its resolution or its refusal.
type _Resolution = ResolvedTemplateJq | StateNotFoundError | ValueValidationError


def is_binding_refusal(exc: BaseException) -> bool:
    """Whether ``exc`` refuses the binding's content (exact type), as opposed to a store or transport failure."""
    return type(exc) in BINDING_REFUSALS


@contextmanager
def _attach_refused_by_name(state: str, template: str) -> Iterator[None]:
    """Refuse an attach the state's stored data stands against, naming only ``state`` and ``template``.

    The refusal keeps its class and carries the full one as its cause, which no door renders; the
    server log tells it.
    """
    named = {"state": state, "template": template}
    try:
        yield
    except SchemaNarrowsError as exc:
        _log_refused_attach(state, template)
        raise SchemaNarrowsError(
            f"state {state!r} has stored records that do not fit template {template!r} — attach the template on the "
            f"state itself first, with a migration program",
            extra=named,
        ) from exc
    except DeclarationInUseError as exc:
        _log_refused_attach(state, template)
        raise DeclarationInUseError(
            f"state {state!r} has pending saves that stand against attaching template {template!r} — retry once they "
            f"are applied, or retry or discard them on the state itself",
            extra=named,
        ) from exc
    except StatePendingSaveTimeoutError as exc:
        _log_refused_attach(state, template)
        raise StatePendingSaveTimeoutError(
            f"state {state!r} still has a pending save that attaching template {template!r} waits for — retry later",
            save_id=exc.save_id,
        ) from exc


def _log_refused_attach(state: str, template: str) -> None:
    """Log the refusal being handled in full, the record or the save it names included."""
    logger.warning("attaching template %r on state %r was refused", template, state, exc_info=True)


class BindingSaveUndoError(StatesError):
    """A binding save did not complete and an attachment it made could not be taken back: it was left behind."""


class BindingSave:
    """The open save region: admits bindings; keeps their attachments on a normal exit, takes them back when undone."""

    def __init__(self, app: TaiMCP, pending: list[tuple[BindingHolder, StateBinding]]) -> None:
        """Open over ``app``'s states, recording each admitted holder's binding into the guard's ``pending``."""
        self._app = app
        self._pending = pending
        self._live: list[tuple[BindingHolder | None, str, str]] = []
        self._closed = False

    @property
    def closed(self) -> bool:
        """Whether the region is closed: undone, or kept by its exit. A closed region admits nothing."""
        return self._closed

    async def admit(self, binding: StateBinding, *, holder: BindingHolder | None) -> None:
        """Validate ``binding`` without writing, then attach its absent declared templates under ``holder``'s scope.

        A refusal or an attach failure takes back what this admission attached and propagates; records
        or pending saves the attach does not fit refuse it by the state's and the template's names. An
        admitted binding is judged by every later admission and attach in the region as if stored,
        so a region spans exactly what its writer commits together. ``holder`` is ``None`` for a
        binding no stored holder carries (a run-once fire).
        """
        if self._closed:
            raise RuntimeError("the binding save region is closed")
        attached: list[tuple[str, str]] = []
        with saving_holder_scope(holder):
            await validate_binding(self._app, binding, holder=holder)
            try:
                for attach in binding.states:
                    for template in attach.templates:
                        if await self._app.states.list_attachments(attach.state, template=template):
                            continue
                        with _attach_refused_by_name(attach.state, template):
                            await self._app.states.attach(attach.state, template, AttachBody(path=[template]))
                        attached.append((attach.state, template))
            except BaseException as exc:
                await self._detach([(holder, state, template) for state, template in attached], cause=exc)
                raise
        self._live.extend((holder, state, template) for state, template in attached)
        if holder is not None:
            self._pending.append((holder, binding))

    async def admit_restored(self, binding: StateBinding, *, holder: BindingHolder | None) -> None:
        """Admit a backup restore's ``binding`` by :func:`validate_restored_binding`: it attaches nothing."""
        if self._closed:
            raise RuntimeError("the binding save region is closed")
        await validate_restored_binding(self._app, binding, holder=holder)
        if holder is not None:
            self._pending.append((holder, binding))

    async def undo(self, *, cause: BaseException | None = None) -> None:
        """Take back every attachment the region made (reverse order) and close the region.

        The body calls it when its writer reports the definition was not written (a row the writer
        skipped or refused); the region's exit calls it on an exception. An attachment that cannot be
        taken back — a record holds a value at its path, or the store failed — stays, and raises
        :class:`BindingSaveUndoError` (from ``cause`` when given) once the others were tried.
        """
        if self._closed:
            raise RuntimeError("the binding save region is closed")
        self._closed = True
        await self._detach(self._live, cause=cause)

    def _close(self) -> None:
        """Close a region its exit keeps, so a reference that outlives the region admits nothing."""
        self._closed = True

    async def _detach(
        self, attached: Sequence[tuple[BindingHolder | None, str, str]], *, cause: BaseException | None
    ) -> None:
        """Take back ``attached`` (holder, state, template) in reverse order; a failure raises once every one was tried.

        An attachment a record already holds a value under is refused, and stays. Why each one stayed is
        logged, not raised: it can name a record.
        """
        failures: list[tuple[BindingHolder | None, str, str, Exception]] = []
        for holder, state, template in reversed(attached):
            try:
                await self._app.states.take_back_attachment(state, template)
            except Exception as exc:
                logger.exception("template %r on state %r could not be taken back", template, state)
                failures.append((holder, state, template, exc))
        if not failures:
            return
        left = ", ".join(
            f"template {template!r} on state {state!r} attached for "
            f"{holder.label() if holder is not None else 'a binding no holder stores'}"
            for holder, state, template, _ in failures
        )
        raise BindingSaveUndoError(
            f"the binding save did not complete and its attachments could not all be detached: {left}; "
            f"the server log tells why"
        ) from (cause if cause is not None else failures[0][3])


@asynccontextmanager
async def binding_save(app: TaiMCP) -> AsyncIterator[BindingSave]:
    """Open a binding save region over ``app``'s states store.

    The region holds the fleet-wide attachments lock — the lock every re-declare, attach, attachment
    declarations rewrite, detach and template replace holds — so no other save and no other schema
    change interleaves with it. The lock is taken once per task: an attach inside the region re-enters
    it, and two regions must not nest across tasks, as the same key taken from a second session
    blocks forever. A save started while another region holds the lock (a restore's import
    included) waits, bounded by the states database DSN's ``statement_timeout``, and then fails
    loudly (an ``OperationalError``, a server error, never a binding refusal).

    On a normal exit a region not undone keeps every admission's attachments; on an exception, or
    when its body undid it, it takes them back. One a record holds a value under stays, and
    :class:`BindingSaveUndoError` names it. The compensation reaches the attachment rows only:
    what a plugin's attach reconciler wrote on the first attach is not reversed.
    """
    async with app.states.attachments_lock():
        with region_bindings_scope() as pending:
            save = BindingSave(app, pending)
            try:
                yield save
            except BaseException as exc:
                if not save.closed:
                    await save.undo(cause=exc)
                raise
            if not save.closed:
                save._close()


@asynccontextmanager
async def saved_binding(app: TaiMCP, binding: StateBinding, *, holder: BindingHolder | None) -> AsyncIterator[None]:
    """A region that admits ``binding`` for ``holder``; the door writes its definition in the body."""
    async with binding_save(app) as save:
        await save.admit(binding, holder=holder)
        yield


@asynccontextmanager
async def restored_binding(app: TaiMCP, binding: StateBinding, *, holder: BindingHolder | None) -> AsyncIterator[None]:
    """A region that admits a backup restore's ``binding`` for ``holder``; the restore writes its definition in it."""
    async with binding_save(app) as save:
        await save.admit_restored(binding, holder=holder)
        yield


async def validate_binding(app: TaiMCP, binding: StateBinding, *, holder: BindingHolder | None) -> None:
    """The one validation of a door binding, run by the dry run and by the save's admission.

    Shape, state, each absent declared template admitted through the attach validators as
    ``attach`` would (under ``holder``'s save scope), named references over the state's
    attachments union the declared templates, rendered and compiled slots, the programs rule, and
    each ``on: "outcome"`` update's program by the rule its run applies.
    Writes nothing. Every stored id a slot names is checked first, as the writer's use of that
    file, before any admission or render.
    """
    await assert_templates_usable(binding_template_refs(binding), ValueValidationError)
    with saving_holder_scope(holder):
        await _validate_attaches(app, binding, restore=False)


async def validate_restored_binding(app: TaiMCP, binding: StateBinding, *, holder: BindingHolder | None) -> None:
    """The backup restore's binding validation: :func:`validate_binding`'s rules, rendering no stored file.

    Each template the binding names must already be attached on its state (the states section
    restores attachments before every section that restores a binding); one that is not is the
    refusal ``template '<t>' is not attached on state '<s>'``. Each stored id a slot names must be
    a stored file the records hold, and a slot that loads one, by id or by a literal or computed
    name, is not rendered (a restore is no principal's use of it); the other slots render and compile.
    """
    await assert_templates_recorded(binding_template_refs(binding), ValueValidationError)
    with saving_holder_scope(holder):
        await _validate_attaches(app, binding, restore=True)


async def _validate_attaches(app: TaiMCP, binding: StateBinding, *, restore: bool) -> None:
    """Run the binding rules over each attach, once every stored id its slots name is checked."""
    for attach in binding.states:
        await _check_templates(app, attach, restore=restore)
        if attach.subject_expr is not None:
            await _compile_slot(app, f"subject_expr for state {attach.state!r}", attach.subject_expr, restore=restore)
        if attach.scope_expr is not None:
            await _compile_slot(app, f"scope_expr for state {attach.state!r}", attach.scope_expr, restore=restore)
        await _refuse_custom_slots_on_programs_state(app, attach)
        resolutions = await _resolve_named_references(app, attach)
        await _validate_injections(app, attach, resolutions, restore=restore)
        await _validate_updates(app, attach, resolutions, restore=restore)


async def _compile_slot(
    app: TaiMCP, slot: str, text: TemplatedText, *, restore: bool, variables: Sequence[str] = ()
) -> None:
    """Render one binding slot and compile its program; on a restore a slot loading a stored file is not rendered.

    Such a slot is rendered and compiled at each run of the binding, as that run's principal.
    """
    if restore and reads_stored_text(text):
        return
    await compile_check(await render_slot(app, slot, text), variables=list(variables))


async def _check_templates(app: TaiMCP, attach: StateAttach, *, restore: bool) -> None:
    """Admit each declared template of ``attach`` not yet attached, at its own path ``[<template>]``.

    Attach-on-use is idempotent: a template already attached on the state is left as it is. A
    restore attaches none, so it refuses an unattached one.
    """
    for template in attach.templates:
        if await app.states.list_attachments(attach.state, template=template):
            continue
        if restore:
            raise StateNotFoundError(f"template {template!r} is not attached on state {attach.state!r}")
        with _attach_refused_by_name(attach.state, template):
            await app.states.check_attach(attach.state, template, AttachBody(path=[template]))


async def _resolve_named_references(app: TaiMCP, attach: StateAttach) -> Iterator[_Resolution]:
    """Resolve every named ``template_jq`` of ``attach`` in ONE batch call, in slot order (injections, then updates).

    Each reference carries its purpose (``"input"`` for an injection, ``"update"`` for an update) and
    the attach's templates as ``declared``. The answer is one item per reference in the same order —
    its resolution or its refusal — consumed by :func:`_next_resolution` as each slot is validated.
    An attach with no named reference makes no call.
    """
    refs = [
        TemplateJqReference(state=attach.state, name=injection.template_jq, purpose="input", declared=attach.templates)
        for injection in attach.input_injections
        if injection.template_jq is not None
    ] + [
        TemplateJqReference(state=attach.state, name=update.template_jq, purpose="update", declared=attach.templates)
        for update in attach.updates
        if update.template_jq is not None
    ]
    results: Sequence[_Resolution] = await app.states.resolve_template_jq_batch(refs) if refs else []
    return iter(results)


def _next_resolution(resolutions: Iterator[_Resolution]) -> ResolvedTemplateJq:
    """The next named slot's resolution, raising its refusal at that slot so the save refuses in slot order."""
    result = next(resolutions)
    if isinstance(result, ResolvedTemplateJq):
        return result
    raise result


async def _programs_templates(app: TaiMCP, attach: StateAttach) -> list[str]:
    """The templates ``attach.state`` holds once ``attach`` is saved whose read regime is ``programs``.

    The state's attachments, in attachment order, then each declared template not yet attached, as
    its stored rendering.
    """
    attached = await app.states.rendered_attachments(attach.state)
    names = [a.template.name for a in attached if a.template.reads == "programs"]
    held = {a.template.name for a in attached}
    for template in attach.templates:
        if template in held:
            continue
        rendered = await app.states.get_rendered_template(template)
        if rendered is not None and rendered.reads == "programs":
            names.append(template)
    return names


async def _refuse_custom_slots_on_programs_state(app: TaiMCP, attach: StateAttach) -> None:
    """Refuse a custom injection or update jq on a state holding a ``programs`` template.

    Such a state's record is read and changed only through its templates' own programs. An
    attach with no custom slot makes no read.
    """
    slots = custom_slots(attach)
    if not slots:
        return
    programs = await _programs_templates(app, attach)
    if not programs:
        return
    raise ValueValidationError(programs_custom_slot_refusal("state binding", slots[0], attach.state, programs))


async def _validate_injections(
    app: TaiMCP, attach: StateAttach, resolutions: Iterator[_Resolution], *, restore: bool
) -> None:
    """Compile each injection's custom jq, or take each named ``template_jq``'s ``"input"`` resolution.

    A named injection carries a ``params`` jq exactly when its program declares params; that jq
    compiles with no variables of its own, as it runs over the run input.
    """
    for injection in attach.input_injections:
        if injection.jq is not None:
            await _compile_slot(
                app, f"injection jq for state {attach.state!r}", injection.jq, restore=restore, variables=["input"]
            )
            continue
        if injection.template_jq is None:
            raise AssertionError
        program = _next_resolution(resolutions)
        if injection.params is None:
            if program.params:
                raise ValueValidationError(
                    f"state binding injection {injection.template_jq!r} on state {attach.state!r} declares params "
                    f"{program.params} but the binding carries no params jq to fill them"
                )
            continue
        if not program.params:
            raise ValueValidationError(
                f"state binding injection {injection.template_jq!r} on state {attach.state!r} declares no params "
                "but the binding carries a params jq"
            )
        await _compile_slot(
            app,
            f"injection params for {injection.template_jq!r} on state {attach.state!r}",
            injection.params,
            restore=restore,
        )


def _refuse_outcome_update(update: StateUpdate, program: ResolvedTemplateJq, state: str) -> None:
    """Refuse an ``on: "outcome"`` update whose program every run refuses to fill."""
    where = f"state binding update {update.template_jq!r} on state {state!r}"
    refusal = outcome_program_refusal(program.params)
    if refusal is not None:
        raise ValueValidationError(f"{where} applies on the reply's outcome but its program {refusal}")


async def _validate_updates(
    app: TaiMCP, attach: StateAttach, resolutions: Iterator[_Resolution], *, restore: bool
) -> None:
    """Compile op_id/custom-jq, take each named update's resolution, and enforce the adapter-params rule.

    An update with no adapter writes the run input as its program's input, so a program declaring
    params needs one. An ``on: "outcome"`` update's program is judged by the rule its run applies.
    """
    for update in attach.updates:
        if update.op_id is not None:
            await _compile_slot(
                app, f"op_id expression for state {attach.state!r}", update.op_id, restore=restore, variables=["input"]
            )
        if update.jq is not None:
            await _compile_slot(
                app, f"update jq for state {attach.state!r}", update.jq, restore=restore, variables=["input", "record"]
            )
        else:
            if update.template_jq is None:
                raise AssertionError
            program = _next_resolution(resolutions)
            if update.on == "outcome":
                _refuse_outcome_update(update, program, attach.state)
            if update.adapter is not None:
                await _compile_slot(
                    app,
                    f"update adapter for state {attach.state!r}",
                    update.adapter,
                    restore=restore,
                    variables=["input"],
                )
            elif program.params:
                carried = (
                    f" (on the reply's outcome its input carries {outcome_input_params(program.params)}; the "
                    f"platform sets {OUTCOME_STATUS_KEY!r})"
                    if update.on == "outcome"
                    else ""
                )
                raise ValueValidationError(
                    f"state binding update {update.template_jq!r} on state {attach.state!r} declares params "
                    f"{program.params} but the binding carries no adapter to fill its input{carried}"
                )


__all__ = [
    "BINDING_REFUSALS",
    "BindingRegion",
    "BindingSave",
    "BindingSaveUndoError",
    "binding_save",
    "is_binding_refusal",
    "restored_binding",
    "saved_binding",
    "validate_binding",
    "validate_restored_binding",
]
