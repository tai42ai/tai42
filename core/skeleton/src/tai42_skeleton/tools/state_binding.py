"""The door-layer state-binding runtime: merge, apply-before and apply-after.

ONE binding shape rides every door (:class:`~tai42_contract.states.StateBinding`). It reaches
the shared dispatch chokepoint through the ambient :class:`~tai42_contract.tools.ToolInvocation`
(a door deposits its own binding; the chokepoint carries it forward and merges it with the
dispatched preset's own binding), and this module is the ONE place the merged binding is
applied — injections into the run input BEFORE the dispatch, updates through the store AFTER
it. Building it here, at the single seam every door flows through, keeps per-door copies from
drifting. Tools never see the binding.

Errors are loud: an unknown state/template, an injection whose jq fails, an update whose apply
fails, a subject that cannot be resolved — each raises and the run's outcome carries it. A
binding's save validation and the attach of its templates live in
:mod:`tai42_skeleton.tools.binding_save`.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from tai42_contract.states import (
    StateAttach,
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
from tai42_kit.utils.data import run_jq_first

from tai42_skeleton.states.service.unit import current_state_unit

if TYPE_CHECKING:
    from tai42_skeleton.app.server import TaiMCP

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DeferredBinding:
    """The merged binding, the run input it saw, and the door id a parking run carries to its terminal.

    Deposited around the OUTERMOST dispatch (after the binding's injections ran) so a run that
    PARKS deep inside can capture the exact binding, input and door the live apply would have used
    — then apply the UPDATES once at its real terminal instead of dropping them on the pause.
    """

    binding: StateBinding
    run_input: dict[str, Any]
    door_id: str


_deferred_binding: ContextVar[DeferredBinding | None] = ContextVar("tai42_deferred_binding", default=None)


def current_deferred_binding() -> DeferredBinding | None:
    """The merged binding, run input and door id the outermost dispatch deposited, or ``None`` under no binding."""
    return _deferred_binding.get()


@contextmanager
def deferred_binding_scope(binding: StateBinding, run_input: dict[str, Any], door_id: str) -> Iterator[None]:
    """Deposit the merged binding (+ its run input + door id) for the span of the outermost dispatch.

    A nested park captures it from :func:`current_deferred_binding`; the token is reset on exit so it
    never leaks past the dispatch.
    """
    token = _deferred_binding.set(DeferredBinding(binding, run_input, door_id))
    try:
        yield
    finally:
        _deferred_binding.reset(token)


async def render_slot(app: TaiMCP, slot: str, text: TemplatedText) -> str:
    """Render one binding jq slot's templated text to its jq program before it is compiled or evaluated.

    The render happens HERE at the door, never inside a contract model validator.
    A slot given by ``id`` is fetched and rendered; a stored id that cannot be fetched, or a
    body (stored or inline) that cannot be rendered, is a LOUD refusal naming the slot, never
    a silent pass or a deferred surprise.
    """
    try:
        return await app.storage.resource_manager.render_templated_text(text)
    except TemplateRenderError as exc:
        raise ValueValidationError(f"state binding {slot} {exc}") from exc


def merge_bindings(door: StateBinding | None, preset: StateBinding | None) -> StateBinding | None:
    """Merge the door's binding with the dispatched preset's own into ONE binding applied once around the run.

    ``None`` on either side yields the other unchanged.

    DOOR-FIRST: door :class:`StateAttach` entries come first, then the preset's. For a state
    named by BOTH, ``subject_expr`` and ``scope_expr`` are each the door's when present, else the
    preset's; ``templates`` are UNIONED (door order first, deduplicated);
    and ``input_injections``/``updates`` are CONCATENATED door-first then preset. No cross-check
    between the two definitions — each validated on its own save.
    """
    if door is None:
        return preset
    if preset is None:
        return door
    order: list[str] = []
    merged: dict[str, StateAttach] = {}
    for attach in (*door.states, *preset.states):
        existing = merged.get(attach.state)
        if existing is None:
            merged[attach.state] = attach
            order.append(attach.state)
            continue
        templates = list(dict.fromkeys([*existing.templates, *attach.templates]))
        merged[attach.state] = existing.model_copy(
            update={
                "templates": templates,
                # Both optional expressions: the door's (``existing``) wins WHEN PRESENT, else the preset's.
                "subject_expr": existing.subject_expr if existing.subject_expr is not None else attach.subject_expr,
                "scope_expr": existing.scope_expr if existing.scope_expr is not None else attach.scope_expr,
                "input_injections": [*existing.input_injections, *attach.input_injections],
                "updates": [*existing.updates, *attach.updates],
            }
        )
    return StateBinding(states=[merged[name] for name in order])


async def _scope_engaged(app: TaiMCP, attach: StateAttach, run_input: dict[str, Any]) -> bool:
    """Return whether ``attach`` engages for this run, from its optional ``scope_expr`` boolean predicate.

    ``scope_expr`` renders to a boolean over the run input: absent engages, ``true`` engages,
    ``false`` SKIPS the state for this run (no injections/updates), and any non-boolean result
    is a loud refusal (never a silent skip).
    """
    if attach.scope_expr is None:
        return True
    expr = await render_slot(app, f"scope_expr for state {attach.state!r}", attach.scope_expr)
    verdict = await run_jq_first(expr, run_input)
    if not isinstance(verdict, bool):
        raise ValueValidationError(
            f"state binding scope_expr for state {attach.state!r} must yield a boolean, got {verdict!r}"
        )
    return verdict


async def _resolve_subject(app: TaiMCP, attach: StateAttach, run_input: dict[str, Any]) -> StateSubject:
    """Resolve the record subject for ``attach`` from its ``subject_expr`` over the run input.

    An absent ``subject_expr`` is the resolver's omitted reference: the ambient context's candidate
    of the state's declared subject kind, refused loudly where the door deposited none. A present
    ``subject_expr`` must yield something: a jq ``null`` is a loud refusal here. Any other value
    is a subject reference the platform's :meth:`app.states.resolve_subject` resolves — a full
    subject object, a ``{kind, key}`` object or a bare key string under the ambient
    :class:`~tai42_contract.states.StateContext` — refusing an unresolvable one with
    :class:`~tai42_contract.states.SubjectRefusedError`.
    """
    if attach.subject_expr is None:
        return await app.states.resolve_subject(attach.state, None)
    expr = await render_slot(app, f"subject_expr for state {attach.state!r}", attach.subject_expr)
    resolved = await run_jq_first(expr, run_input)
    if resolved is None:
        raise ValueValidationError(
            f"state binding subject_expr for state {attach.state!r} must yield a non-empty key string or a full "
            f"subject object, got {resolved!r}"
        )
    return await app.states.resolve_subject(attach.state, resolved)


async def apply_binding_injections(app: TaiMCP, binding: StateBinding, arguments: dict[str, Any]) -> None:
    """Inject each engaged attach's ``input_injections`` into ``arguments`` in place BEFORE the dispatch.

    Per engaged attach, the named ``template_jq`` (input purpose) injections are evaluated first,
    together, in ONE :meth:`app.states.eval_template_jq_batch` call in injection order: each takes
    as its ``$params`` the object its ``params`` jq yields over ``arguments`` as they stand before
    the attach (``{}`` when it carries none). Then the custom ``jq`` injections run, in order, each
    over the subject's record (its ``.``), read once per attach, with the run input bound as
    ``$input``. Every value lands at its injection's ``into``. An attach whose ``scope_expr``
    predicate is ``false`` is skipped.
    """
    for attach in binding.states:
        if not await _scope_engaged(app, attach, arguments):
            continue
        subject = await _resolve_subject(app, attach, arguments)
        await _inject_template_values(app, attach, subject, arguments)
        await _inject_custom_values(app, attach, subject, arguments)


async def _inject_template_values(
    app: TaiMCP, attach: StateAttach, subject: StateSubject, arguments: dict[str, Any]
) -> None:
    """Evaluate ``attach``'s named injections in one batch call and place each value at its ``into``.

    Every ``params`` jq runs before any value is placed, so each sees the run input as it stood
    before the attach. An attach with no named injection makes no call.
    """
    named = [injection for injection in attach.input_injections if injection.template_jq is not None]
    if not named:
        return
    calls = [await _template_call(app, attach.state, injection, arguments) for injection in named]
    results = await app.states.eval_template_jq_batch(attach.state, subject, calls)
    for injection, result in zip(named, results, strict=True):
        arguments[injection.into] = result.value


async def _template_call(
    app: TaiMCP, state: str, injection: StateInjection, arguments: dict[str, Any]
) -> TemplateJqCall:
    """The batch call of one named injection: its program name and the ``$params`` object its ``params`` jq yields.

    A ``params`` jq that yields anything but an object is a loud refusal.
    """
    if injection.template_jq is None:
        raise AssertionError
    if injection.params is None:
        return TemplateJqCall(name=injection.template_jq, args={})
    jq = await render_slot(app, f"injection params for {injection.template_jq!r} on state {state!r}", injection.params)
    args = await run_jq_first(jq, arguments)
    if not isinstance(args, dict):
        raise ValueValidationError(
            f"state binding injection params for {injection.template_jq!r} on state {state!r} must yield an "
            f"object, got {args!r}"
        )
    return TemplateJqCall(name=injection.template_jq, args=args)


async def _inject_custom_values(
    app: TaiMCP, attach: StateAttach, subject: StateSubject, arguments: dict[str, Any]
) -> None:
    """Run ``attach``'s custom injections in order over ONE read of the subject's record, each value at its ``into``.

    An attach with no custom injection reads nothing.
    """
    record_data: dict[str, Any] | None = None
    for injection in attach.input_injections:
        if injection.jq is None:
            continue
        if record_data is None:
            record = await app.states.read(attach.state, subject)
            record_data = record.data if record is not None else {}
        jq = await render_slot(app, f"injection jq for state {attach.state!r}", injection.jq)
        arguments[injection.into] = await run_jq_first(jq, record_data, variables={"input": arguments})


async def _resolve_op_id(
    app: TaiMCP, state: str, op_id_expr: TemplatedText | None, run_input: dict[str, Any], output: Any
) -> str | None:
    """Resolve an update's optional ``op_id`` idempotency key from its rendered expression over the tool output.

    ``.`` is the tool output; the run input is bound as ``$input``. ``null`` means no key. A
    non-string, non-null result is a loud refusal.
    """
    if op_id_expr is None:
        return None
    expr = await render_slot(app, f"op_id expression for state {state!r}", op_id_expr)
    value = await run_jq_first(expr, output, variables={"input": run_input})
    if value is None or isinstance(value, str):
        return value
    raise ValueValidationError(f"state binding op_id expression must yield a string or null, got {value!r}")


async def _attach_update_writes(
    app: TaiMCP,
    attach: StateAttach,
    subject: StateSubject,
    arguments: dict[str, Any],
    output: Any,
    door_id: str,
) -> list[tuple[StateBatchWrite, bool]]:
    """Build one engaged attach's ``updates`` into its write set over the tool ``output``.

    Each write is paired with whether its update applies on the reply's outcome. The subject's record
    is read ONCE and every custom update authors ``$record`` against that one snapshot. A write
    carries an ``op_id`` only where its update's author gives one.
    """
    writes: list[tuple[StateBatchWrite, bool]] = []
    record_data: dict[str, Any] | None = None
    for update in attach.updates:
        op_id = await _resolve_op_id(app, attach.state, update.op_id, arguments, output)
        if update.template_jq is not None:
            if update.adapter is not None:
                adapter = await render_slot(app, f"update adapter for state {attach.state!r}", update.adapter)
                adapted = await run_jq_first(adapter, output, variables={"input": arguments})
            else:
                adapted = arguments
            write = StateBatchWrite(
                state=attach.state,
                subject=subject,
                template_jq=update.template_jq,
                input=adapted,
                op_id=op_id,
                origin=WriteOrigin(consumer="template_jq", meta={"template_jq": update.template_jq}),
            )
            writes.append((write, update.on == "outcome"))
            continue
        if update.jq is None:
            raise AssertionError
        if record_data is None:
            record = await app.states.read(attach.state, subject)
            record_data = record.data if record is not None else {}
        jq = await render_slot(app, f"update jq for state {attach.state!r}", update.jq)
        ops = await run_jq_first(jq, output, variables={"input": arguments, "record": record_data})
        if not isinstance(ops, list):
            raise ValueValidationError(
                f"state binding custom update jq for state {attach.state!r} must return an op batch "
                f"(a list), got {type(ops).__name__}"
            )
        write = StateBatchWrite(
            state=attach.state,
            subject=subject,
            ops=ops,
            op_id=op_id,
            origin=WriteOrigin(consumer=f"door:{door_id}"),
        )
        writes.append((write, update.on == "outcome"))
    return writes


async def apply_binding_updates(
    app: TaiMCP,
    binding: StateBinding,
    arguments: dict[str, Any],
    output: Any,
    door_id: str,
    *,
    idempotency_scope: str | None = None,
) -> None:
    """Build every engaged attach's ``updates`` into ONE write set and apply it as ONE transaction after the dispatch.

    A named ``template_jq`` (update purpose) shapes its ``.input`` from the ``adapter`` over the
    tool output (its ``.``) with the run input bound as ``$input`` (or the run input directly
    when it declares no adapter) and is queued as a ``template_jq`` write; a custom ``jq`` authors
    the whole op batch over the tool output (its ``.``) with the run input bound as ``$input`` and
    the record as ``$record``, queued as an ``ops`` write. The subject's record is read ONCE per
    engaged attach, and every custom update of that attach authors ``$record`` against that one
    snapshot; the ops then land sequentially and atomically as one pending save. Every queued
    item across every engaged attach is staged and enqueued ONCE, so a run's whole update set
    lands or fails together.

    Single-writer identity: a TEMPLATE update writes as one door-independent writer keyed on
    its resolved program name (the SAME update from any door on one state is one writer); a
    CUSTOM update writes as the door's own writer (``door_id`` = the dispatched definition).
    An attach whose ``scope_expr`` predicate is ``false`` is skipped.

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
    repeat of a written set evaluates nothing; a set that was not written is evaluated again.
    """
    if idempotency_scope is not None:
        await _apply_set_once(
            app, binding, arguments, output, door_id, set_key=f"tai42:park-binding-set:{idempotency_scope}"
        )
        return
    attaches = [attach for attach in binding.states if await _scope_engaged(app, attach, arguments)]
    on_result, on_outcome = await _evaluate_updates(app, attaches, arguments, output, door_id)
    unit = current_state_unit()
    if unit is None:
        await app.states.enqueue_batch(on_result, on_outcome=on_outcome)
    elif on_result or on_outcome:
        await unit.stage(on_result, on_outcome=on_outcome)


async def _evaluate_updates(
    app: TaiMCP, attaches: list[StateAttach], arguments: dict[str, Any], output: Any, door_id: str
) -> tuple[list[StateBatchWrite], list[StateBatchWrite]]:
    """The writes of every attach's ``updates``: those on the result, and those held for the reply's outcome."""
    writes: list[tuple[StateBatchWrite, bool]] = []
    for attach in attaches:
        subject = await _resolve_subject(app, attach, arguments)
        writes.extend(await _attach_update_writes(app, attach, subject, arguments, output, door_id))
    return [write for write, held in writes if not held], [write for write, held in writes if held]


async def _apply_set_once(
    app: TaiMCP, binding: StateBinding, arguments: dict[str, Any], output: Any, door_id: str, *, set_key: str
) -> None:
    """Write ``binding``'s update set as a save of its own under ``set_key``, unless a delivery has written it.

    The unit is opened around the evaluation, so ``$record`` is the committed record and nothing a caller's unit has
    staged. A set with no update to make asks the store nothing.
    """
    attaches = [attach for attach in binding.states if attach.updates and await _scope_engaged(app, attach, arguments)]
    if not attaches or await app.states.write_set_recorded(set_key):
        return
    try:
        async with app.states.open_unit() as unit:
            on_result, on_outcome = await _evaluate_updates(app, attaches, arguments, output, door_id)
            await unit.stage(on_result, on_outcome=on_outcome)
            await unit.commit(set_key=set_key)
    except Exception as exc:
        # A recorded key means the whole set is durable: another delivery wrote it meanwhile, and what failed here was
        # computed over the record that delivery changed.
        if not await app.states.write_set_recorded(set_key):
            raise
        logger.info("state binding: update set %s is already written; this evaluation failed: %s", set_key, exc)
