"""The door-layer state-binding runtime: merge, apply-before and apply-after.

ONE binding shape rides every door (:class:`~tai42_contract.states.StateBinding`). It reaches
the shared dispatch chokepoint through the ambient :class:`~tai42_contract.tools.ToolInvocation`
(a door deposits its own binding; the chokepoint carries it forward and merges it with the
dispatched preset's own binding), and this module is the ONE place the merged binding is
applied — each attach's scope and subject settled once and its injections written into the run
input BEFORE the dispatch, updates through the store to the settled records AFTER it. Building it
here, at the single seam every door flows through, keeps per-door copies from drifting. Tools never
see the binding.

Errors are loud: an unknown state/template, an injection whose jq fails, an update whose apply
fails, a subject that cannot be resolved — each raises and the run's outcome carries it. A
binding's save validation and the attach of its templates live in
:mod:`tai42_skeleton.tools.binding_save`.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from tai42_contract.states import (
    SettledAttach,
    SettledUpdate,
    StateBatchWrite,
    StateBinding,
    StateInjection,
    StateSubject,
    TemplateJqCall,
    WriteOrigin,
)
from tai42_contract.states.errors import (
    ValueValidationError,
)
from tai42_contract.template import TemplatedText, TemplateRenderError
from tai42_kit.presets import preset_owner
from tai42_kit.utils.data.jq_library_provider import bound_view
from tai42_kit.utils.data.jq_util import run_jq_first

from tai42_skeleton.ownership.standing import acting_owner
from tai42_skeleton.states.service.unit import current_state_unit
from tai42_skeleton.template.stored_uses import TextHolder, held_by

if TYPE_CHECKING:
    from tai42_skeleton.app.server import TaiMCP

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True, kw_only=True)
class _Held:
    """Whose a part of a binding is: the ``preset`` whose own binding holds it, or the ``owner`` of the door's.

    Exactly one is set, as on a :class:`~tai42_contract.states.SettledUpdate`.
    """

    preset: str | None = None
    owner: str | None = None

    def __post_init__(self) -> None:
        if (self.preset is None) == (self.owner is None):
            raise ValueError("a part of a state binding carries exactly one of preset and owner")


@dataclass(frozen=True, slots=True)
class HeldText(_Held):
    """An expression of a binding, with whose it is."""

    text: TemplatedText


@dataclass(frozen=True, slots=True)
class HeldInjection(_Held):
    """An injection of a binding, with whose it is."""

    injection: StateInjection


@dataclass(frozen=True, slots=True)
class RunAttach(_Held):
    """One attach a run applies: each part with whose binding it is of, since a door's and a preset's merge into one.

    The attach itself is whose binding names its state, the door's where both do.
    """

    state: str
    subject_expr: HeldText | None
    scope_expr: HeldText | None
    input_injections: list[HeldInjection]
    updates: list[SettledUpdate]


def run_attaches(
    binding: StateBinding | None, *, preset: str | None = None, owner: str | None = None
) -> list[RunAttach]:
    """The attaches of ``binding``, each part with whose it is; none of no binding.

    They are the own ones of ``preset``, or a door's: its record's ``owner``'s, the caller's where neither is given.
    """
    if binding is None:
        return []
    if preset is None and owner is None:
        owner = acting_owner()

    def held(text: TemplatedText | None) -> HeldText | None:
        return None if text is None else HeldText(text, preset=preset, owner=owner)

    return [
        RunAttach(
            state=attach.state,
            subject_expr=held(attach.subject_expr),
            scope_expr=held(attach.scope_expr),
            input_injections=[
                HeldInjection(injection, preset=preset, owner=owner) for injection in attach.input_injections
            ],
            updates=[SettledUpdate(update=update, preset=preset, owner=owner) for update in attach.updates],
            preset=preset,
            owner=owner,
        )
        for attach in binding.states
    ]


class _Owners:
    """Whom each part of a binding runs as in one use of it: the injections before a run, or the updates after it.

    A door's part runs as the owner it carries, a preset's as the preset's, read once per use as its record stands;
    a preset that is gone raises :class:`~tai42_kit.presets.PresetGoneError`.
    """

    def __init__(self) -> None:
        self._read: dict[str, str] = {}

    async def of(self, part: _Held | SettledUpdate) -> str:
        """The principal ``part`` runs as."""
        if part.owner is not None:
            return part.owner
        if part.preset is None:
            raise AssertionError
        if part.preset not in self._read:
            self._read[part.preset] = await preset_owner(part.preset)
        return self._read[part.preset]


async def _record_data(app: TaiMCP, state: str, subject: StateSubject, owner: str) -> dict[str, Any]:
    """The document of ``subject``'s record as ``owner`` reads it, empty with no record."""
    record = await app.states.read(state, subject, principal=owner)
    return record.data if record is not None else {}


async def render_slot(app: TaiMCP, slot: str, text: TemplatedText, holder: TextHolder | None = None) -> str:
    """Render one binding jq slot's templated text to its jq program before it is compiled or evaluated.

    The render happens HERE at the door, never inside a contract model validator.
    A slot given by ``id`` is fetched and rendered; a stored id that cannot be fetched, or a
    body (stored or inline) that cannot be rendered, is a LOUD refusal naming the slot, never
    a silent pass or a deferred surprise. The stored texts it names are used with the right of the
    principal ``holder`` answers, the caller's where it is absent.
    """
    manager = app.storage.resource_manager
    try:
        if holder is None:
            return await manager.render_templated_text(text)
        return await manager.render_held_text(text, holder)
    except TemplateRenderError as exc:
        raise ValueValidationError(f"state binding {slot} {exc}") from exc


async def _run_slot(
    app: TaiMCP,
    slot: str,
    owner: str,
    text: TemplatedText,
    payload: Any,
    *,
    variables: dict[str, Any] | None = None,
) -> Any:
    """Render ``text``, a jq slot of a part ``owner`` runs, as ``owner`` and run it over ``payload`` in their view."""
    program = await render_slot(app, slot, text, held_by(owner))
    async with bound_view(owner):
        return await run_jq_first(program, payload, variables=variables)


def merge_bindings(door: list[RunAttach], preset: list[RunAttach]) -> list[RunAttach]:
    """Merge the door's attaches with the dispatched preset's own into those applied once around the run.

    DOOR-FIRST: the door's attaches come first, then the preset's. A state either side names more
    than once has a record per attach, so its attaches stand as they are written. For any other
    state named by BOTH, ``subject_expr`` and ``scope_expr`` are each the door's when present, else
    the preset's; and ``input_injections``/``updates`` are CONCATENATED door-first then preset. No
    cross-check between the two definitions — each validated on its own save.
    """
    in_door = Counter(attach.state for attach in door)
    in_preset = Counter(attach.state for attach in preset)
    shared = {state for state, count in in_door.items() if count == in_preset[state] == 1}
    presets = {attach.state: attach for attach in preset if attach.state in shared}
    return [
        *(_merge_attach(attach, presets[attach.state]) if attach.state in shared else attach for attach in door),
        *(attach for attach in preset if attach.state not in shared),
    ]


def _merge_attach(door: RunAttach, preset: RunAttach) -> RunAttach:
    """The one attach of a state the door's binding and the preset's each name once."""
    return RunAttach(
        state=door.state,
        subject_expr=door.subject_expr if door.subject_expr is not None else preset.subject_expr,
        scope_expr=door.scope_expr if door.scope_expr is not None else preset.scope_expr,
        input_injections=[*door.input_injections, *preset.input_injections],
        updates=[*door.updates, *preset.updates],
        preset=door.preset,
        owner=door.owner,
    )


async def _scope_engaged(app: TaiMCP, owners: _Owners, attach: RunAttach, run_input: dict[str, Any]) -> bool:
    """Return whether ``attach`` engages for this run, from its optional ``scope_expr`` boolean predicate.

    ``scope_expr`` renders to a boolean over the run input: absent engages, ``true`` engages,
    ``false`` SKIPS the state for this run (no injections/updates), and any non-boolean result
    is a loud refusal (never a silent skip).
    """
    if attach.scope_expr is None:
        return True
    owner = await owners.of(attach.scope_expr)
    slot = f"scope_expr for state {attach.state!r}"
    verdict = await _run_slot(app, slot, owner, attach.scope_expr.text, run_input)
    if not isinstance(verdict, bool):
        raise ValueValidationError(
            f"state binding scope_expr for state {attach.state!r} must yield a boolean, got {verdict!r}"
        )
    return verdict


async def _resolve_subject(app: TaiMCP, owners: _Owners, attach: RunAttach, run_input: dict[str, Any]) -> StateSubject:
    """Resolve the record subject for ``attach`` from its ``subject_expr`` over the run input.

    An absent ``subject_expr`` is the resolver's omitted reference: the ambient context's candidate
    of the state's declared subject kind, refused loudly where the door deposited none. A present
    ``subject_expr`` must yield something: a jq ``null`` is a loud refusal here. Any other value
    is a subject reference the platform's :meth:`app.states.resolve_subject` resolves — a full
    subject object, a ``{kind, key}`` object or a bare key string under the ambient
    :class:`~tai42_contract.states.StateContext` — refusing an unresolvable one with
    :class:`~tai42_contract.states.SubjectRefusedError`. It is resolved as the expression's owner, or, with none,
    as the attach's.
    """
    if attach.subject_expr is None:
        return await app.states.resolve_subject(attach.state, None, principal=await owners.of(attach))
    owner = await owners.of(attach.subject_expr)
    slot = f"subject_expr for state {attach.state!r}"
    resolved = await _run_slot(app, slot, owner, attach.subject_expr.text, run_input)
    if resolved is None:
        raise ValueValidationError(
            f"state binding subject_expr for state {attach.state!r} must yield a non-empty key string or a full "
            f"subject object, got {resolved!r}"
        )
    return await app.states.resolve_subject(attach.state, resolved, principal=owner)


async def apply_binding_injections(
    app: TaiMCP, attaches: list[RunAttach], arguments: dict[str, Any]
) -> list[SettledAttach]:
    """Inject each engaged attach's ``input_injections`` into ``arguments`` in place BEFORE the dispatch.

    Every attach's scope and subject are settled first, over ``arguments`` as they stand before any
    injection; the engaged ones are returned, for :func:`apply_binding_updates` to write to the records
    the injections read.

    Per engaged attach, the named ``template_jq`` (input purpose) injections are evaluated first,
    together, in ONE :meth:`app.states.eval_template_jq_batch` call in injection order: each takes
    as its ``$params`` the object its ``params`` jq yields over ``arguments`` as they stand before
    the attach (``{}`` when it carries none). Then the custom ``jq`` injections run, in order, each
    over the subject's record (its ``.``), read once per attach and owner, with the run input bound as
    ``$input``. Every value lands at its injection's ``into``. An attach whose ``scope_expr``
    predicate is ``false`` is skipped. Each part runs as its owner, whom the state's use is asked of.
    """
    owners = _Owners()
    engaged = [
        (attach, await _resolve_subject(app, owners, attach, arguments))
        for attach in attaches
        if await _scope_engaged(app, owners, attach, arguments)
    ]
    for attach, subject in engaged:
        await _inject_template_values(app, owners, attach, subject, arguments)
        await _inject_custom_values(app, owners, attach, subject, arguments)
    return [SettledAttach(state=attach.state, subject=subject, updates=attach.updates) for attach, subject in engaged]


async def _inject_template_values(
    app: TaiMCP, owners: _Owners, attach: RunAttach, subject: StateSubject, arguments: dict[str, Any]
) -> None:
    """Evaluate ``attach``'s named injections in one batch call and place each value at its ``into``.

    Every ``params`` jq runs before any value is placed, so each sees the run input as it stood
    before the attach. An attach with no named injection makes no call.
    """
    named = [held for held in attach.input_injections if held.injection.template_jq is not None]
    if not named:
        return
    calls = [await _template_call(app, owners, attach.state, held, arguments) for held in named]
    results = await app.states.eval_template_jq_batch(attach.state, subject, calls)
    for held, result in zip(named, results, strict=True):
        arguments[held.injection.into] = result.value


async def _template_call(
    app: TaiMCP, owners: _Owners, state: str, held: HeldInjection, arguments: dict[str, Any]
) -> TemplateJqCall:
    """The batch call of one named injection: its program name and the ``$params`` object its ``params`` jq yields.

    A ``params`` jq that yields anything but an object is a loud refusal.
    """
    injection = held.injection
    if injection.template_jq is None:
        raise AssertionError
    owner = await owners.of(held)
    if injection.params is None:
        return TemplateJqCall(name=injection.template_jq, args={}, principal=owner)
    slot = f"injection params for {injection.template_jq!r} on state {state!r}"
    args = await _run_slot(app, slot, owner, injection.params, arguments)
    if not isinstance(args, dict):
        raise ValueValidationError(
            f"state binding injection params for {injection.template_jq!r} on state {state!r} must yield an "
            f"object, got {args!r}"
        )
    return TemplateJqCall(name=injection.template_jq, args=args, principal=owner)


async def _inject_custom_values(
    app: TaiMCP, owners: _Owners, attach: RunAttach, subject: StateSubject, arguments: dict[str, Any]
) -> None:
    """Run ``attach``'s custom injections in order over the subject's record, each value at its ``into``.

    Each owner among them reads the record once. An attach with no custom injection reads nothing.
    """
    records: dict[str, dict[str, Any]] = {}
    for held in attach.input_injections:
        injection = held.injection
        if injection.jq is None:
            continue
        owner = await owners.of(held)
        if owner not in records:
            records[owner] = await _record_data(app, attach.state, subject, owner)
        slot = f"injection jq for state {attach.state!r}"
        arguments[injection.into] = await _run_slot(
            app, slot, owner, injection.jq, records[owner], variables={"input": arguments}
        )


async def _resolve_op_id(
    app: TaiMCP, state: str, owner: str, settled: SettledUpdate, run_input: dict[str, Any], output: Any
) -> str | None:
    """Resolve an update's optional ``op_id`` idempotency key from its rendered expression over the tool output.

    ``.`` is the tool output; the run input is bound as ``$input``. ``null`` means no key. A
    non-string, non-null result is a loud refusal.
    """
    if settled.update.op_id is None:
        return None
    slot = f"op_id expression for state {state!r}"
    value = await _run_slot(app, slot, owner, settled.update.op_id, output, variables={"input": run_input})
    if value is None or isinstance(value, str):
        return value
    raise ValueValidationError(f"state binding op_id expression must yield a string or null, got {value!r}")


async def _attach_update_writes(
    app: TaiMCP,
    owners: _Owners,
    attach: SettledAttach,
    arguments: dict[str, Any],
    output: Any,
    door_id: str,
) -> list[tuple[StateBatchWrite, bool]]:
    """Build one settled attach's ``updates`` into its write set over the tool ``output``.

    Each write is paired with whether its update applies on the reply's outcome. The subject's record
    is read ONCE per owner of its custom updates, each authoring ``$record`` against its owner's one
    snapshot. A write carries an ``op_id`` only where its update's author gives one, and its update's
    owner, whom the state's use is asked of.
    """
    writes: list[tuple[StateBatchWrite, bool]] = []
    records: dict[str, dict[str, Any]] = {}
    for settled in attach.updates:
        update = settled.update
        owner = await owners.of(settled)
        op_id = await _resolve_op_id(app, attach.state, owner, settled, arguments, output)
        if update.template_jq is not None:
            if update.adapter is not None:
                slot = f"update adapter for state {attach.state!r}"
                adapted = await _run_slot(app, slot, owner, update.adapter, output, variables={"input": arguments})
            else:
                adapted = arguments
            write = StateBatchWrite(
                state=attach.state,
                subject=attach.subject,
                template_jq=update.template_jq,
                input=adapted,
                op_id=op_id,
                origin=WriteOrigin(consumer="template_jq", meta={"template_jq": update.template_jq}),
                principal=owner,
            )
            writes.append((write, update.on == "outcome"))
            continue
        if update.jq is None:
            raise AssertionError
        if owner not in records:
            records[owner] = await _record_data(app, attach.state, attach.subject, owner)
        slot = f"update jq for state {attach.state!r}"
        ops = await _run_slot(
            app, slot, owner, update.jq, output, variables={"input": arguments, "record": records[owner]}
        )
        if not isinstance(ops, list):
            raise ValueValidationError(
                f"state binding custom update jq for state {attach.state!r} must return an op batch "
                f"(a list), got {type(ops).__name__}"
            )
        write = StateBatchWrite(
            state=attach.state,
            subject=attach.subject,
            ops=ops,
            op_id=op_id,
            origin=WriteOrigin(consumer=f"door:{door_id}"),
            principal=owner,
        )
        writes.append((write, update.on == "outcome"))
    return writes


async def apply_binding_updates(
    app: TaiMCP,
    attaches: list[SettledAttach],
    arguments: dict[str, Any],
    output: Any,
    door_id: str,
    *,
    idempotency_scope: str | None = None,
) -> None:
    """Build every settled attach's ``updates`` into ONE write set and apply it as ONE transaction after the dispatch.

    A named ``template_jq`` (update purpose) shapes its ``.input`` from the ``adapter`` over the
    tool output (its ``.``) with the run input bound as ``$input`` (or the run input directly
    when it declares no adapter) and is queued as a ``template_jq`` write; a custom ``jq`` authors
    the whole op batch over the tool output (its ``.``) with the run input bound as ``$input`` and
    the record as ``$record``, queued as an ``ops`` write. The subject's record is read ONCE per
    attach and owner, and every custom update authors ``$record`` against that one snapshot; the
    ops then land sequentially and atomically as one pending save. Every queued item across every
    attach is staged and enqueued ONCE, so a run's whole update set lands or fails together.

    Single-writer identity: a TEMPLATE update writes as one door-independent writer keyed on
    its resolved program name (the SAME update from any door on one state is one writer); a
    CUSTOM update writes as the door's own writer (``door_id`` = the dispatched definition).

    The LIVE apply (``idempotency_scope`` is ``None``) is a part of its caller's work. While a states
    unit of work is bound to the caller's scope the write set STAGES into it rather than landing in
    the store — so these binding writes read back within the scope and roll back with a discard,
    exactly as the facet's own read seam serves a bound unit; with no unit open the set is staged
    into a fresh unit and committed as one pending save, applied after the caller returns, before any
    later reader of its subjects reads.

    An update with ``on: "outcome"`` is held by the unit for the conversation turn's reply
    (``on_outcome`` of :meth:`~tai42_contract.states.StateUnit.stage`) instead of staged: it applies
    when the reply reaches its first announced delivery status, with that status on its input. The
    staged and held updates are one write set, all or nothing. Off a conversation turn it is refused
    loudly.

    ``idempotency_scope`` makes a DEFERRED apply (a parked run's updates applied at its real
    terminal) land exactly once under at-least-once delivery. The run's end stands whatever becomes of
    the caller's work, so the set is always a save of its own, never staged into a unit the caller has
    open, and reads the committed record. The set has one key under its scope, recorded by the
    transaction that writes it: of several deliveries the one whose key lands writes the whole set, and
    the others write nothing, also where their evaluation fails over the record the set has changed. A
    repeat of a written set evaluates nothing, and so does a set closed by :func:`close_update_set`; any
    other set that was not written is evaluated again.
    """
    if idempotency_scope is not None:
        await _apply_set_once(app, attaches, arguments, output, door_id, set_key=_update_set_key(idempotency_scope))
        return
    on_result, on_outcome = await _evaluate_updates(app, attaches, arguments, output, door_id)
    unit = current_state_unit()
    if unit is None:
        await app.states.enqueue_batch(on_result, on_outcome=on_outcome)
    elif on_result or on_outcome:
        await unit.stage(on_result, on_outcome=on_outcome)


def _update_set_key(idempotency_scope: str) -> str:
    """The ledger key of the one update set applied under ``idempotency_scope``."""
    return f"tai42:park-binding-set:{idempotency_scope}"


async def close_update_set(app: TaiMCP, idempotency_scope: str) -> None:
    """Close the update set of ``idempotency_scope``: no deferred apply under it writes anything from here on.

    A deferred apply under way either wrote its set before this returns, or writes nothing.
    """
    await app.states.record_write_set(_update_set_key(idempotency_scope))


async def _evaluate_updates(
    app: TaiMCP, attaches: list[SettledAttach], arguments: dict[str, Any], output: Any, door_id: str
) -> tuple[list[StateBatchWrite], list[StateBatchWrite]]:
    """The writes of every attach's ``updates``: those on the result, and those held for the reply's outcome."""
    owners = _Owners()
    writes: list[tuple[StateBatchWrite, bool]] = []
    for attach in attaches:
        writes.extend(await _attach_update_writes(app, owners, attach, arguments, output, door_id))
    return [write for write, held in writes if not held], [write for write, held in writes if held]


async def _apply_set_once(
    app: TaiMCP, attaches: list[SettledAttach], arguments: dict[str, Any], output: Any, door_id: str, *, set_key: str
) -> None:
    """Write the update set of ``attaches`` as a save of its own under ``set_key``, unless it is written or closed.

    The unit is opened around the evaluation, so ``$record`` is the committed record and nothing a caller's unit has
    staged. A set with no update to make asks the store nothing.
    """
    if not any(attach.updates for attach in attaches) or await app.states.write_set_recorded(set_key):
        return
    try:
        async with app.states.open_unit() as unit:
            on_result, on_outcome = await _evaluate_updates(app, attaches, arguments, output, door_id)
            await unit.stage(on_result, on_outcome=on_outcome)
            await unit.commit(set_key=set_key)
    except Exception as exc:
        # A recorded key means the set is settled meanwhile: another delivery wrote it whole, and what failed here was
        # computed over the record that delivery changed, or the end of its run closed it.
        if not await app.states.write_set_recorded(set_key):
            raise
        logger.info(
            "state binding: update set %s is already written or closed; this evaluation failed: %s", set_key, exc
        )
