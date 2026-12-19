"""Driving the generic resume continuation of an async ``ask`` park and delivering its terminal.

An async park stores a generic ``continuation_tool`` and the ``continuation_identity``
to run it as. When the park resolves — a human/callback ANSWER, or the expiry
reaper — the continuation runs bound to the stored identity (never the answerer's),
carrying only ``{interaction_id, ask_result, answered_by}``. The seam is consumer-agnostic: it runs
a registered tool name under a rebound execution identity and knows nothing of the
driver's resume state. Firing the drive once per resolving claim, and redelivering it
from the durable continuation-due record, lives in
:mod:`tai42_skeleton.interactions.continuation_dispatch`.

The drive resumes the run, DELIVERS its terminal through the one platform ladder
(``drive_and_deliver`` → :mod:`tai42_skeleton.interactions.delivery_ladder`: fire the run's
out-of-band address, else park a waiting outcome on its subject, else drop), and clears the continuation-due record
only after the terminal is delivered. A record still present past a healthy drive's window
is the reaper's signal to redeliver. Delivery is at-least-once — a redelivery (or a
slow-but-healthy drive the reaper laps) may re-drive the same run — so every ladder rung is
IDEMPOTENT, keyed by the run's per-run ``completion_id``: an address fire dedupes, a waiting
outcome writes once, and re-driving is harmless.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AbstractContextManager, AsyncExitStack, asynccontextmanager, nullcontext
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_contract.errors import ErrorKind
from tai42_contract.interactions import (
    EXPIRY_ANSWER,
    NO_RUN_RESULT,
    PARK_COMPLETION_FAILED,
    AskAnswer,
    CallerAskLanding,
    DeliveryAddress,
    NoRunResult,
    ParkRunTakenDownError,
    RunFailed,
    RunTerminalFailed,
    declare_caller_ask_landing,
)
from tai42_contract.presets import PresetParkStages, preset_output_failed_outcome
from tai42_contract.states import StateBinding, StateContext, SubjectCandidates
from tai42_contract.tools import RunDelivery, run_delivery
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.interactions.park_giveup import ParkGiveUpFailure, ParkGiveUpOutcome, fire_park_giveup
from tai42_kit.presets import PresetOutputError, run_output_stages
from tai42_kit.utils.detached_util import mark_detached_run, reset_detached_run

from tai42_skeleton.authz.execution import IdentityBindError, bind_execution_identity
from tai42_skeleton.conversations import working_signal
from tai42_skeleton.conversations.reply_to import resolve_ask_reply_to
from tai42_skeleton.interactions.delivery_ladder import (
    deliver_run_outcome,
    deliver_terminal,
    end_unbound_park,
    is_nonterminal,
)
from tai42_skeleton.interactions.drive_end import completing_owed_kills
from tai42_skeleton.interactions.park_turn_writes import (
    finish_turn_writes_unmade,
    held_turn,
    park_turn_writes,
    settle_resumed_turn_writes,
)
from tai42_skeleton.interactions.run_completion import apply_deferred_binding, run_completion_id
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.runs.chokepoint import resume_lineage, resume_origin
from tai42_skeleton.states.context import current_state_context, state_context
from tai42_skeleton.tools.run_value import tool_return_value
from tai42_skeleton.tools.stage_frames import current_drive_output_stages, drive_output_stages

#: The door a parked or deferred run resumes through, under the identity it captured.
CONTINUATION_DOOR = DoorDeclaration(
    name="continuation",
    identity="continuation",
    thread="one-shot",
    may_start=("tool-run", "model-call"),
    studio_page="interactions",
    owner=__name__,
)

# The out-of-band delivery address the platform captured on a resumed interaction: the door that
# started the run, or ``None`` for a receiver-less run.
_Delivery = DeliveryAddress | None

logger = logging.getLogger(__name__)

__all__ = ["drive_and_deliver"]


async def _stay_parked(
    store: InteractionStore,
    interaction_id: str,
    park_context: StateContext | None,
    drive_context: StateContext | None,
    *,
    receives_outcome: bool,
) -> None:
    """Leave a non-terminal step parked: nothing is delivered and the due record is cleared.

    Receiver-less, the writes the park context's turn held for its reply are parked first, since no
    record lands to park them; a live receiver resolves the park (:func:`_resolve_live`), and its own
    turn lands and parks what it then holds.
    """
    if receives_outcome:
        await _resolve_live(store, interaction_id, park_context, drive_context)
        return
    await park_turn_writes(park_context, interaction_id)
    await clear_due(store, interaction_id)


async def ticket_stands(
    store: InteractionStore, interaction_id: str, run_delivery_id: str | None, park_context: StateContext | None
) -> bool:
    """Whether the resume's continuation-due ticket still stands; logs at INFO when it is gone.

    The kill seam revokes the ticket of every park of a run it takes down, so a receiver-less resume
    that was already driving when the kill landed reads it gone and delivers nothing. When the run's
    taken-down mark stands, what the drive held under the park turn is finished unmade
    (:func:`finish_turn_writes_unmade`): the run ends without a reply. A ticket gone with no such mark
    was cleared by another drive of the same resume, whose reply settles the turn.
    """
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        stands = await store.continuation_due_present(r, interaction_id)
        taken_down = not stands and run_delivery_id is not None and await store.run_killed(r, run_delivery_id)
    if taken_down:
        logger.info(
            "interaction %s resumed to a terminal after its run was taken down; nothing is delivered", interaction_id
        )
        await finish_turn_writes_unmade(held_turn(park_context))
    elif not stands:
        logger.info(
            "interaction %s resumed to a terminal whose continuation-due ticket is gone; nothing is delivered",
            interaction_id,
        )
    return stands


async def clear_due(store: InteractionStore, interaction_id: str) -> None:
    """Clear the durable continuation-due record for a resolved resume.

    Opens its own client — a detached drive outlives the resolving door's connection.
    """
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        await store.clear_continuation_due(r, interaction_id)


async def _resolve_live(
    store: InteractionStore,
    interaction_id: str,
    park_context: StateContext | None,
    drive_context: StateContext | None,
) -> None:
    """A live receiver's resolution of the park: clear its due record, then settle the park turn's held writes.

    The park turn's held writes follow the turn the receiver's reply lands under
    (:func:`settle_resumed_turn_writes`). The order is the design: while the due record stands, the
    reaper may still re-drive the run under the park's own context and land its reply under the park
    turn, which must find the writes there. A failed settle is counted and raised by the outbox to the
    receiver, whose turn then lands without the reply.
    """
    await clear_due(store, interaction_id)
    await settle_resumed_turn_writes(held_turn(park_context), drive_context)


async def _state_resumed(
    store: InteractionStore,
    *,
    interaction_id: str,
    run_delivery_id: str | None,
    receives_outcome: bool,
) -> None:
    """Tell the run's working signal that ``interaction_id`` was answered and which of its questions still stand.

    Reads the run's open questions only when a signal runs for the run in this process. A
    receiver-less drive's run is keyed by its completion id; a drive with a live receiver states it
    for the receiver's run. A failed read is logged and the signal is left as it is: the run is
    unaffected.
    """
    if run_delivery_id is None:
        return
    run_id = working_signal.current_run_id() if receives_outcome else run_completion_id(run_delivery_id)
    if run_id is None or not working_signal.has_loop(run_id):
        return
    try:
        async with client_ctx(RedisClient, interactions_settings().redis) as r:
            pending = await store.pending_run_members(r, run_delivery_id, excluding=interaction_id)
    except Exception:
        logger.error(
            "interaction %s: reading its run's open questions for the working signal failed; the signal is unchanged",
            interaction_id,
            exc_info=True,
        )
        return
    working_signal.resumed(run_id, interaction_id, pending=pending)


def continuation_state(park_context: StateContext | None) -> StateContext:
    """The context a park's continuation work runs under: the park's captured context under the ``continuation`` door.

    The park's candidates, thread, actor, turn and inbound are kept; a park that captured no
    context resumes with no subject, no thread and no actor. ``run`` is the ambient context's, never
    the park's: only an outermost dispatch deposits it, so work done inside an open dispatch names
    that dispatch's row.
    """
    ambient = current_state_context()
    run = ambient.run if ambient is not None else None
    if park_context is None:
        return StateContext(door=CONTINUATION_DOOR.name, candidates=None, thread=None, run=run)
    return park_context.model_copy(update={"door": CONTINUATION_DOOR.name, "run": run})


@asynccontextmanager
async def continuation_frame(
    identity: str, fingerprint: str | None, park_context: StateContext | None
) -> AsyncIterator[None]:
    """The ``continuation`` door's deposit: the park's identity rebound, its context under ``continuation``.

    Every act that runs as the park's run enters it once, at its root — a resume's drive and a
    give-up through :func:`continuation_scope`, a kill's delivery of an addressed run's terminal
    and a form's reaction handler directly.
    """
    async with bind_execution_identity(
        identity, bound_fingerprint=fingerprint or "", door=CONTINUATION_DOOR.name, owner=None
    ):
        with state_context(continuation_state(park_context)):
            yield


@asynccontextmanager
async def continuation_scope(
    identity: str,
    fingerprint: str | None,
    interaction_id: str,
    park_context: StateContext | None,
    caller_ask_landing: CallerAskLanding | None,
    chain_keys: Sequence[str],
    *,
    mark_detached: bool,
) -> AsyncIterator[None]:
    """Bind the frame a park's continuation work runs in: its identity, door, origin, lineage and landing.

    Each resume path to a park's continuation work enters this frame once, at its root. It enters
    the ``continuation`` door's deposit (:func:`continuation_frame`: the park's stored execution
    ``identity`` rebound, never the answerer's, and its captured ``StateContext`` re-deposited under
    the ``continuation`` door, so the resumed run's writes land on the park's subject, its actor
    kept), names ``resume_origin(interaction_id)``, deposits ``resume_lineage(chain_keys)`` — the
    chained calls the park recorded it is nested under, whose chain-delivery fires the resume
    authorization admits inside this frame — and RE-ESTABLISHES the park's caller-ask landing, the
    door's declaration the park stored. A caller-ask landing is declared by a door, or by a run that
    takes the questions of a run it holds; the declaration in force is that of whoever waits for the
    outcome, so a resumer that waits declares its own over this one, and a resume with nobody waiting
    goes on under the door's. ``mark_detached`` flags the
    work detached so a set synchronous turn budget never cancels a legitimately long out-of-band
    resume.
    """
    detached_token = mark_detached_run() if mark_detached else None
    try:
        async with continuation_frame(identity, fingerprint, park_context):
            with (
                resume_origin(interaction_id),
                resume_lineage(chain_keys),
                declare_caller_ask_landing(caller_ask_landing),
            ):
                yield
    finally:
        if detached_token is not None:
            reset_detached_run(detached_token)


async def _run_continuation(
    tool: str,
    interaction_id: str,
    answer: Any,
    park_asked_by: Sequence[str] = (),
    *,
    answered_by: str,
    reply_to_medium_message_id: str | None,
    params: dict[str, str] | None,
) -> Any:
    """Run ``tool`` with ``{interaction_id, ask_result, answered_by}`` inside the park's continuation frame.

    ``ask_result`` is the value the parked call reads in place of the ask, always the
    :class:`~tai42_contract.interactions.AskAnswer` JSON a synchronous ask returns, its ``reply_to``
    resolved here from the ask's thread (so a redelivery reads the record as it is then). On an
    expiry its ``answer`` is the expiry marker and ``reply_to`` and ``params`` are null.
    ``answered_by`` is who resolved the park: the answering principal's id, or the machinery's
    provenance where the machinery resolved it.

    The frame (:func:`continuation_scope`, entered by :func:`drive_and_deliver`) binds
    ``resume_origin(interaction_id)`` UNCONDITIONALLY (the origin names the interaction being
    resumed regardless of who receives the outcome); the parking run's call chain is restored
    (passed as ``continues_chain`` so the continuation tool's own name is not re-added), and the
    ``run_tool`` return value is ALWAYS taken and returned.

    The run-DELIVERY context settle (re-establishing the stored context, or leaving the
    resumer's own in place) is the caller's — :func:`drive_and_deliver` binds it around this drive
    by ``receives_outcome``, with the park's captured output stages.

    Inside the frame, before the continuation runs, the park's answer stages map the AskAnswer JSON,
    as a preset's live output stage maps what its asking base returns; they do not run on an expiry
    or a failure. A refusal ends the park through its driver's give-up handlers in this same
    frame (:func:`_give_up_on_answer_stage`); the continuation never runs.
    """
    ask_result = await _ask_answer_json(interaction_id, answer, reply_to_medium_message_id, params)
    stages = current_drive_output_stages()
    if stages is not None and stages.answer and not _is_expiry_or_failure(answer):
        refusal: PresetOutputError | None = None
        try:
            ask_result = await run_output_stages(stages.answer, ask_result)
        except PresetOutputError as exc:
            refusal = exc
        if refusal is not None:
            return await _give_up_on_answer_stage(tool, interaction_id, refusal)
    arguments = {"interaction_id": interaction_id, "ask_result": ask_result, "answered_by": answered_by}
    return await tai42_app.tools.run_tool(tool, arguments, continues_chain=park_asked_by)


def _is_expiry_or_failure(answer: Any) -> bool:
    """Whether ``answer`` is the expiry marker or a failure, which the answer stages do not map."""
    return answer == EXPIRY_ANSWER or isinstance(answer, RunFailed)


async def _ask_answer_json(
    interaction_id: str, answer: Any, reply_to_medium_message_id: str | None, params: dict[str, str] | None
) -> dict[str, Any]:
    """The ``AskAnswer`` JSON a synchronous ask returns for ``answer``, its quoted message resolved."""
    reply_to = (
        None
        if reply_to_medium_message_id is None
        else await resolve_ask_reply_to(interaction_id, reply_to_medium_message_id)
    )
    return AskAnswer(answer=answer, reply_to=reply_to, params=params).model_dump(mode="json")


async def _give_up_on_answer_stage(tool: str, interaction_id: str, refusal: PresetOutputError) -> Any:
    """End a park whose answer stage refused the answer, through its driver's give-up handlers.

    Each handler is handed the refusal as a :class:`ParkGiveUpFailure` (an upstream error, no
    transport). A handler's returned ``RunFailed`` is the run's failed terminal, raised as
    :class:`RunTerminalFailed` with its ``reply``; any other return is the drive's result, as the
    continuation ``tool`` would return it (:func:`giveup_drive_value`). With no handler owning the
    park the run fails with the preset's FAILED outcome and no ``reply``.
    """
    text = str(refusal)
    outcome = preset_output_failed_outcome(refusal.preset, text)
    handled = await fire_park_giveup(
        interaction_id, ParkGiveUpFailure(outcome, text, "PresetOutputError", ErrorKind.UPSTREAM_ERROR, False)
    )
    if handled is None:
        raise RunTerminalFailed(outcome)
    result = giveup_drive_value(tool, handled)
    if isinstance(result, RunFailed):
        raise RunTerminalFailed(result.outcome, reply=result.reply)
    return result


def giveup_drive_value(tool: str, handled: ParkGiveUpOutcome) -> Any:
    """A give-up handler's outcome as the value a drive of the park through its continuation ``tool`` returns.

    A drive's value is what ``run_tool`` returns for ``tool``; a handler's return never passes
    ``run_tool``, so it takes the same :func:`tool_return_value` here, and a value a drive would refuse
    raises the same :class:`~tai42_skeleton.tools.run_value.ToolResultEncodingError`. A ``RunFailed``
    is the run's failure, read by type, and passes as it is.
    """
    if isinstance(handled.result, RunFailed):
        return handled.result
    return tool_return_value(tool, handled.result)


async def apply_terminal_stages(stages: PresetParkStages | None, result: Any) -> Any:
    """``result`` with the park's terminal stages applied; a refusal raises the run's :class:`RunTerminalFailed`.

    A ``RunFailed`` and a re-park
    (:func:`~tai42_skeleton.interactions.delivery_ladder.is_nonterminal`) pass through untouched.
    """
    if stages is None or not stages.terminal or is_nonterminal(result) or isinstance(result, RunFailed):
        return result
    try:
        return await run_output_stages(stages.terminal, result)
    except PresetOutputError as exc:
        raise RunTerminalFailed(preset_output_failed_outcome(exc.preset, str(exc))) from exc


async def _deliver_receiverless_failure(
    store: InteractionStore,
    *,
    interaction_id: str,
    failure: RunTerminalFailed,
    delivery: DeliveryAddress | None,
    run_delivery_id: str | None,
    candidates: SubjectCandidates | None,
    park_context: StateContext | None,
) -> None:
    """Deliver a receiver-less drive's FAILED terminal through the ladder while its ticket stands, then clear it."""
    if not await ticket_stands(store, interaction_id, run_delivery_id, park_context):
        return
    await deliver_terminal(
        store,
        interaction_id=interaction_id,
        outcome=failure.outcome,
        status=PARK_COMPLETION_FAILED,
        delivery=delivery,
        run_delivery_id=run_delivery_id,
        candidates=candidates,
        reply=failure.reply,
    )
    await clear_due(store, interaction_id)


async def _deliver_receiverless_outcome(
    store: InteractionStore,
    *,
    interaction_id: str,
    result: Any,
    delivery: DeliveryAddress | None,
    run_delivery_id: str | None,
    candidates: SubjectCandidates | None,
    park_context: StateContext | None,
    deferred_binding: StateBinding | None,
    run_input: Mapping[str, Any] | None,
    door_id: str | None,
) -> None:
    """Deliver a receiver-less drive's terminal (:func:`deliver_run_outcome`) while its ticket stands; clear it."""
    if not await ticket_stands(store, interaction_id, run_delivery_id, park_context):
        return
    await deliver_run_outcome(
        store,
        interaction_id=interaction_id,
        result=result,
        delivery=delivery,
        run_delivery_id=run_delivery_id,
        candidates=candidates,
        deferred_binding=deferred_binding,
        run_input=run_input,
        door_id=door_id,
    )
    await clear_due(store, interaction_id)


async def _end_unbound_drive(
    store: InteractionStore,
    *,
    interaction_id: str,
    refusal: IdentityBindError,
    run_delivery_id: str | None,
    candidates: SubjectCandidates | None,
    receives_outcome: bool,
    park_context: StateContext | None,
    drive_context: StateContext | None,
) -> NoRunResult:
    """End a drive whose park's identity cannot be bound; the continuation never runs and is never redelivered.

    A live receiver owns the refusal: the park is resolved and the refusal propagates to it.
    Receiver-less, the park ends through :func:`end_unbound_park` while its ticket stands, what its
    turn held is finished unmade (the run ends without a reply), then the record is cleared.
    """
    if receives_outcome:
        await _resolve_live(store, interaction_id, park_context, drive_context)
        raise refusal
    if not await ticket_stands(store, interaction_id, run_delivery_id, park_context):
        return NO_RUN_RESULT
    await end_unbound_park(
        store,
        interaction_id=interaction_id,
        refusal=refusal,
        run_delivery_id=run_delivery_id,
        candidates=candidates,
    )
    await finish_turn_writes_unmade(held_turn(park_context))
    await clear_due(store, interaction_id)
    return NO_RUN_RESULT


async def drive_and_deliver(
    store: InteractionStore,
    *,
    identity: str,
    fingerprint: str | None,
    tool: str,
    interaction_id: str,
    answer: Any,
    answered_by: str,
    reply_to_medium_message_id: str | None,
    params: dict[str, str] | None,
    park_context: StateContext | None,
    resumer_context: StateContext | None,
    park_asked_by: Sequence[str],
    caller_ask_landing: CallerAskLanding | None = None,
    chain_keys: Sequence[str] = (),
    delivery: _Delivery,
    run_delivery_id: str | None,
    candidates: SubjectCandidates | None,
    receives_outcome: bool,
    deferred_binding: StateBinding | None = None,
    run_input: Mapping[str, Any] | None = None,
    door_id: str | None = None,
    output_stages: PresetParkStages | None = None,
    session: str | None = None,
) -> Any:
    """The ONE delivery chokepoint every continuation runs through — drive, then deliver its terminal.

    ``park_context`` is the park's own stored state context; ``resumer_context`` is the one a live
    receiver's drive runs under (the park's, under the receiver's turn), ``None`` without a
    receiver or where the park captured no context. A receiver-less drive runs under the park's own.

    The whole body — the drive, the deferred door-binding apply over the terminal and the terminal's
    delivery — runs inside the park's continuation frame (:func:`continuation_scope`), entered here
    once. Settles the run-DELIVERY context by ``receives_outcome`` and drives the continuation
    (``_run_continuation``), then delivers what comes back:

    * WITHOUT a live receiver (``receives_outcome=False`` — the detached answer/expiry/reaper drive)
      it re-establishes the resumed interaction's OWN stored run-delivery context around the drive
      (``run_delivery(RunDelivery(...))``), so the run keeps its ``run_delivery_id`` and address and
      a re-park stores the same pair; WITH a live receiver (``receives_outcome=True`` — a ``visit``
      adoption) it re-establishes NOTHING, leaving the resumer's own ambient context in place.
    * a non-terminal re-park / buffered step stays parked — nothing is delivered, the due record is
      cleared, and the value is returned for a caller (``visit``) to normalise; receiver-less, the
      state writes the park context's turn held for its reply are parked first, since no record
      lands to park them;
    * a session's ask (``session`` set) delivers nothing: its continuation handed the end to its session;
    * a terminal WITH a live inline receiver is RETURNED to it, nothing is fired;
    * a terminal WITHOUT a receiver runs the ladder (``deliver_terminal``: fire the address, else
      subject-track, else drop);
    * a ``RunTerminalFailed`` is a TERMINAL to deliver FAILED — with a live receiver it clears the
      due record and propagates; without one it delivers FAILED through the ladder, its ``outcome``
      the opaque payload the delivery carries whole;
    * a PLAIN raise is keyed on ``receives_outcome``: a live receiver clears the due
      record and the error propagates to the resumer; a receiver-less drive KEEPS the record and
      surfaces the error loudly (the reaper redelivers);
    * a park identity the builder refuses (:class:`IdentityBindError`) runs nothing and is never
      redelivered (:func:`_end_unbound_drive`); any other fault of the bind is a plain raise.

    A non-failing RETURN is always a SUCCESS (a failure is the ``RunTerminalFailed`` raise, never a
    returned status-keyed value), so a delivered terminal carries ``PARK_COMPLETION_SUCCEEDED``
    without any inspection of the returned value.

    On a real terminal SUCCESS — both branches, a live inline receiver and a receiver-less drive —
    the run's DEFERRED door binding updates apply over the terminal output (``apply_deferred_binding``),
    so a run that parked to ask writes the door updates the pause dropped; never on a
    ``RunTerminalFailed`` or a re-park, matching the live apply which runs only on a clean output.

    Past its whole body, its frame left, a drive of a park with a run completes the kills its run
    owes where the run was taken down meanwhile (:func:`completing_owed_kills`), at every return and
    every raise it ends through.

    A receiver-less terminal is delivered only while the resume's continuation-due ticket stands;
    the kill seam clears the ticket of every park it reaches — siblings and nested runs alike — so
    a resume that was already driving when the kill landed delivers nothing. A drive the facet
    refuses because its run was taken down (``ParkRunTakenDownError``) propagates to a live
    receiver and, receiver-less, delivers nothing and is logged at INFO. A receiver-less run taken
    down ends without a reply, so what its park turn held is finished unmade; a live receiver's own
    turn lands and settles what it held.

    ``output_stages`` are the preset output stages the park captured, bound around the drive
    (:func:`~tai42_skeleton.tools.stage_frames.drive_output_stages`): the answer stages map the
    ``AskAnswer`` JSON before the continuation receives it as its ``ask_result``, the chained
    stages settle a chained run's terminal fired inside the drive, and the terminal stages map a
    terminal success before the deferred binding reads it and before it is delivered; a terminal
    stage's refusal is a ``RunTerminalFailed`` handled as above.

    A receiver-less drive of a run addressed to a thread holds the run's working signal for its
    whole body, and every drive first tells the signal the answer landed (``_state_resumed``).

    The due record is cleared only AFTER a terminal is delivered, so a transient delivery failure
    leaves it for the reaper. A live receiver settles the park turn's held writes right after that
    clear, by the receiver's turn (:func:`_resolve_live`). Returns the inline receiver's outcome (or
    the non-terminal value); a receiver-less drive returns
    :data:`~tai42_contract.interactions.NO_RUN_RESULT`, its terminal delivered out of band.
    """
    from tai42_skeleton.tools.state_binding import deferred_binding_scope

    drive_context = resumer_context if receives_outcome else park_context
    run_delivery_ctx: AbstractContextManager[Any] = (
        nullcontext()
        if receives_outcome
        else run_delivery(RunDelivery(run_delivery_id, delivery) if run_delivery_id is not None else None)
    )
    # Re-establish the run's deferred door binding around the resume drive, EXACTLY as the delivery
    # address is re-established above: so a run that asks AGAIN mid-drive re-captures the SAME per-run
    # binding onto the re-park (``resolve_async_continuation`` reads it off this scope), rather than
    # losing it — the generic resume tool carries no binding of its own. The final terminal applies it
    # once, keyed on the run's unchanged ``completion_id``.
    deferred_ctx: AbstractContextManager[Any] = (
        deferred_binding_scope(deferred_binding, dict(run_input), door_id)
        if deferred_binding is not None and run_input is not None and door_id is not None
        else nullcontext()
    )
    # The run owes its user a reply while this receiver-less drive runs: hold its working signal
    # for the whole drive and delivery. A drive with a live receiver holds nothing; the receiver's
    # own signal covers it.
    park_thread = park_context.thread if park_context is not None else None
    signal_ctx: AbstractContextManager[None] = (
        nullcontext()
        if receives_outcome or run_delivery_id is None or delivery is None or park_thread is None
        else working_signal.hold(run_completion_id(run_delivery_id), thread_id=park_thread)
    )
    async with completing_owed_kills(store, run_delivery_id), AsyncExitStack() as frame:
        try:
            await frame.enter_async_context(
                continuation_scope(
                    identity,
                    fingerprint,
                    interaction_id,
                    drive_context,
                    caller_ask_landing,
                    chain_keys,
                    mark_detached=not receives_outcome,
                )
            )
        except IdentityBindError as refusal:
            return await _end_unbound_drive(
                store,
                interaction_id=interaction_id,
                refusal=refusal,
                run_delivery_id=run_delivery_id,
                candidates=candidates,
                receives_outcome=receives_outcome,
                park_context=park_context,
                drive_context=drive_context,
            )
        with signal_ctx:
            await _state_resumed(
                store,
                interaction_id=interaction_id,
                run_delivery_id=run_delivery_id,
                receives_outcome=receives_outcome,
            )
            park_failed: RunTerminalFailed | None = None
            try:
                with run_delivery_ctx, deferred_ctx, drive_output_stages(output_stages):
                    result = await _run_continuation(
                        tool,
                        interaction_id,
                        answer,
                        park_asked_by,
                        answered_by=answered_by,
                        reply_to_medium_message_id=reply_to_medium_message_id,
                        params=params,
                    )
                    result = await apply_terminal_stages(output_stages, result)
            except RunTerminalFailed as exc:
                if receives_outcome:
                    # A live receiver owns the failure: resolve the park and propagate it to the resumer.
                    await _resolve_live(store, interaction_id, park_context, drive_context)
                    raise
                park_failed = exc
                result = None
            except ParkRunTakenDownError:
                if receives_outcome:
                    # A live receiver learns the run was taken down: resolve the park and propagate.
                    await _resolve_live(store, interaction_id, park_context, drive_context)
                    raise
                # The kill's revoke already cleared this park's ticket: nothing is delivered or kept, and
                # what the drive held under the park turn is finished unmade.
                logger.info(
                    "interaction %s: its run was taken down while its answer was in flight; nothing is delivered",
                    interaction_id,
                )
                await finish_turn_writes_unmade(held_turn(park_context))
                return NO_RUN_RESULT
            except Exception:
                # A PLAIN raise: a live receiver resolves the park and the error propagates; a
                # receiver-less drive KEEPS the record (never cleared here) and surfaces loudly, so the
                # reaper redelivers idempotently — the only path that does not lose a receiver-less outcome.
                if receives_outcome:
                    await _resolve_live(store, interaction_id, park_context, drive_context)
                raise

            if park_failed is not None:
                await _deliver_receiverless_failure(
                    store,
                    interaction_id=interaction_id,
                    failure=park_failed,
                    delivery=delivery,
                    run_delivery_id=run_delivery_id,
                    candidates=candidates,
                    park_context=park_context,
                )
                return NO_RUN_RESULT

            return await _deliver_drive_return(
                store,
                interaction_id=interaction_id,
                result=result,
                receives_outcome=receives_outcome,
                delivery=delivery,
                run_delivery_id=run_delivery_id,
                candidates=candidates,
                park_context=park_context,
                drive_context=drive_context,
                deferred_binding=deferred_binding,
                run_input=run_input,
                door_id=door_id,
                session=session,
            )


async def _deliver_drive_return(
    store: InteractionStore,
    *,
    interaction_id: str,
    result: Any,
    receives_outcome: bool,
    delivery: _Delivery,
    run_delivery_id: str | None,
    candidates: SubjectCandidates | None,
    park_context: StateContext | None,
    drive_context: StateContext | None,
    deferred_binding: StateBinding | None,
    run_input: Mapping[str, Any] | None,
    door_id: str | None,
    session: str | None,
) -> Any:
    """Hand a drive's non-failing return on: a re-park stays parked, a live receiver takes it, else the ladder.

    A session's ask (``session`` set) names no run to deliver to: its continuation hands the end to its session,
    and the drive ends at its return.
    """
    if session is not None:
        await clear_due(store, interaction_id)
        return result
    if is_nonterminal(result):
        await _stay_parked(store, interaction_id, park_context, drive_context, receives_outcome=receives_outcome)
        return result

    if receives_outcome:
        # A live inline receiver takes the run's outcome; nothing is fired. The run's deferred door
        # updates apply over the terminal output before the record is cleared.
        await apply_deferred_binding(
            deferred_binding=deferred_binding,
            run_input=run_input,
            door_id=door_id,
            output=result,
            run_delivery_id=run_delivery_id,
        )
        await _resolve_live(store, interaction_id, park_context, drive_context)
        return result

    await _deliver_receiverless_outcome(
        store,
        interaction_id=interaction_id,
        result=result,
        delivery=delivery,
        run_delivery_id=run_delivery_id,
        candidates=candidates,
        park_context=park_context,
        deferred_binding=deferred_binding,
        run_input=run_input,
        door_id=door_id,
    )
    return NO_RUN_RESULT


def _current_state_context_for_park() -> StateContext | None:
    """The ambient state context a park records for its resume, or ``None`` when the park ran under no state context.

    The resume re-deposits the original door's subject + write provenance. Read at request-build time, inside the
    parking turn's own context.
    """
    return current_state_context()
