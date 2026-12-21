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
from collections.abc import Sequence
from contextlib import AbstractContextManager, AsyncExitStack, nullcontext
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.errors import ErrorKind
from tai42_contract.interactions import (
    EXPIRY_ANSWER,
    NO_RUN_RESULT,
    PARK_COMPLETION_FAILED,
    AskAnswer,
    CallerAskLanding,
    DeferredBinding,
    DeliveryAddress,
    NoRunResult,
    ParkRunTakenDownError,
    ResumeBuffered,
    RunFailed,
    RunTerminalFailed,
    deferred_binding_scope,
)
from tai42_contract.presets import PresetParkStages, preset_output_failed_outcome
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.tools import RunDelivery, run_delivery
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.interactions.park_drivers import ParkGiveUpFailure
from tai42_kit.interactions.park_index import DriveInProgressError
from tai42_kit.interactions.park_wait import give_up
from tai42_kit.presets import PresetOutputError, run_output_stages
from tai42_kit.utils.uncancellable_wait import finish_after_failure

from tai42_skeleton.authz.execution import IdentityBindError
from tai42_skeleton.conversations import working_signal
from tai42_skeleton.conversations.reply_to import resolve_ask_reply_to
from tai42_skeleton.interactions.continuation_due import (
    clear_due,
    leave_to_live_drive,
    make_due_now,
    ticket_stands,
)
from tai42_skeleton.interactions.continuation_frame import continuation_scope
from tai42_skeleton.interactions.delivery_ladder import (
    deliver_run_outcome,
    deliver_terminal,
    end_unbound_park,
    is_nonterminal,
)
from tai42_skeleton.interactions.drive_end import completing_owed_kills
from tai42_skeleton.interactions.owed_delivery import OwedDelivery, noting_owed_delivery
from tai42_skeleton.interactions.park_turn_writes import (
    finish_turn_writes_unmade,
    held_turn,
    park_turn_writes,
    settle_resumed_turn_writes,
)
from tai42_skeleton.interactions.run_completion import (
    apply_deferred_binding,
    run_completion_id,
)
from tai42_skeleton.interactions.run_end import TakenEnd, answering_run, take_run_end
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.tools.run_value import tool_return_value
from tai42_skeleton.tools.stage_frames import current_drive_output_stages, drive_output_stages

# The out-of-band delivery address the platform captured on a resumed interaction: the door that
# started the run, or ``None`` for a receiver-less run.
_Delivery = DeliveryAddress | None

logger = logging.getLogger(__name__)

# The raises of a drive that say what comes of its answer: its run's failed end, its run taken down, its step driven by
# another. Any other raise, a cancel included, leaves the answer to be delivered again.
_OwnedRaise = RunTerminalFailed | ParkRunTakenDownError | DriveInProgressError

# The longest a drive that raised waits for its record to be made due: one write.
_DUE_NOW_TIMEOUT_SECONDS = 10.0

__all__ = ["drive_and_deliver"]


async def _stay_parked(
    store: InteractionStore,
    interaction_id: str,
    park_context: StateContext | None,
    drive_context: StateContext | None,
    *,
    receives_outcome: bool,
    owed: bool,
) -> None:
    """Leave a non-terminal step parked: nothing is delivered and the due record is cleared.

    Receiver-less, the writes the park context's turn held for its reply are parked first, since no
    record lands to park them; a live receiver resolves the park (:func:`_resolve_live`), and its own
    turn lands and parks what it then holds.
    """
    if receives_outcome:
        await _resolve_live(store, interaction_id, park_context, drive_context, owed=owed)
        return
    await park_turn_writes(park_context, interaction_id)
    await clear_due(store, interaction_id)


async def _resolve_live(
    store: InteractionStore,
    interaction_id: str,
    park_context: StateContext | None,
    drive_context: StateContext | None,
    *,
    owed: bool,
) -> None:
    """A live receiver's resolution of the park: clear its due record, then settle the park turn's held writes.

    Where the drive left a waiting run untold (``owed``), the record is made due at once in place of cleared, the
    writes settled first: its redelivery then tells what is left, and nothing of the reply is its to land.

    The park turn's held writes follow the turn the receiver's reply lands under
    (:func:`settle_resumed_turn_writes`). The order is the design: while the due record stands, the
    reaper may still re-drive the run under the park's own context and land its reply under the park
    turn, which must find the writes there. A failed settle is counted and raised by the outbox to the
    receiver, whose turn then lands without the reply.
    """
    if not owed:
        await clear_due(store, interaction_id)
    await settle_resumed_turn_writes(held_turn(park_context), drive_context)
    if owed:
        await make_due_now(store, interaction_id)


async def _end_live_raise(
    store: InteractionStore,
    raised: _OwnedRaise,
    *,
    interaction_id: str,
    run_delivery_id: str | None,
    park_context: StateContext | None,
    drive_context: StateContext | None,
    owed: bool,
) -> None:
    """End a drive whose live receiver reads ``raised``, by the type of ``raised`` alone.

    A ``RunTerminalFailed`` recorded its end and a run taken down has none: the park is resolved. A live drive of the
    step keeps the record, its deadline moved.
    """
    if isinstance(raised, DriveInProgressError):
        await leave_to_live_drive(store, interaction_id, run_delivery_id)
    else:
        await _resolve_live(store, interaction_id, park_context, drive_context, owed=owed)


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
    or a failure. A refusal gives the park up through its driver in this same frame
    (:func:`_give_up_on_answer_stage`); the continuation never runs.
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
    """End a park whose answer stage refused the answer, given up through the driver that holds it.

    The driver is handed the refusal as a :class:`ParkGiveUpFailure` (an upstream error, no transport, its answer not
    abandoned). A returned ``RunFailed`` is the run's failed terminal, raised as :class:`RunTerminalFailed` with its
    ``reply`` and the run it names; any other return is the drive's result, as the continuation ``tool`` would return
    it (:func:`giveup_drive_value`). Where no driver holds the park the run fails with the preset's FAILED outcome
    and no ``reply``.
    """
    text = str(refusal)
    outcome = preset_output_failed_outcome(refusal.preset, text)
    failure = ParkGiveUpFailure(
        outcome, text, "PresetOutputError", ErrorKind.UPSTREAM_ERROR, False, answer_abandoned=False
    )
    handled = await give_up(interaction_id, failure)
    if handled is None:
        raise RunTerminalFailed(outcome)
    result = giveup_drive_value(tool, handled)
    if isinstance(result, RunFailed):
        raise RunTerminalFailed(result.outcome, reply=result.reply, run_delivery_id=result.run_delivery_id)
    return result


def giveup_drive_value(tool: str, handled: Any) -> Any:
    """What a give-up returned as the value a drive of the park through its continuation ``tool`` returns.

    A drive's value is what ``run_tool`` returns for ``tool``; a give-up's never passes ``run_tool``, so it takes the
    same :func:`tool_return_value` here, and a value a drive would refuse raises the same
    :class:`~tai42_skeleton.tools.run_value.ToolResultEncodingError`. A ``RunFailed`` is the run's failure, read by
    type, and passes as it is.
    """
    if isinstance(handled, RunFailed):
        return handled
    return tool_return_value(tool, handled)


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
    """Deliver a receiver-less drive's FAILED terminal through the ladder while its ticket stands, then clear it.

    The ticket is the question's run's; the failure goes out under the id of the run it names.
    """
    if not await ticket_stands(store, interaction_id, run_delivery_id, park_context):
        return
    await deliver_terminal(
        store,
        interaction_id=interaction_id,
        outcome=failure.outcome,
        status=PARK_COMPLETION_FAILED,
        delivery=delivery,
        run_delivery_id=failure.run_delivery_id or run_delivery_id,
        candidates=candidates,
        reply=failure.reply,
    )
    await clear_due(store, interaction_id)


async def _end_receiverless_raise(
    store: InteractionStore,
    raised: _OwnedRaise,
    *,
    interaction_id: str,
    delivery: DeliveryAddress | None,
    run_delivery_id: str | None,
    candidates: SubjectCandidates | None,
    park_context: StateContext | None,
) -> None:
    """End a receiver-less drive that raised, by the type of ``raised`` alone.

    A ``RunTerminalFailed`` is the run's FAILED terminal, delivered. A run taken down delivers nothing: the
    kill's revoke already cleared the park's ticket, and what the drive held under the park turn is
    finished unmade. A live drive of the step keeps the record, its deadline moved.
    """
    if isinstance(raised, RunTerminalFailed):
        await _deliver_receiverless_failure(
            store,
            interaction_id=interaction_id,
            failure=raised,
            delivery=delivery,
            run_delivery_id=run_delivery_id,
            candidates=candidates,
            park_context=park_context,
        )
    elif isinstance(raised, ParkRunTakenDownError):
        logger.info(
            "interaction %s: its run was taken down while its answer was in flight; nothing is delivered",
            interaction_id,
        )
        await finish_turn_writes_unmade(held_turn(park_context))
    else:
        await leave_to_live_drive(store, interaction_id, run_delivery_id)


async def _deliver_receiverless_outcome(
    store: InteractionStore,
    *,
    interaction_id: str,
    end: TakenEnd,
    delivery: DeliveryAddress | None,
    run_delivery_id: str | None,
    candidates: SubjectCandidates | None,
    park_context: StateContext | None,
) -> None:
    """Deliver a receiver-less drive's terminal (:func:`deliver_run_outcome`) while its ticket stands; clear it.

    ``run_delivery_id`` is the question's run, which the ticket is of; ``end`` is delivered under its own run's.
    """
    if not await ticket_stands(store, interaction_id, run_delivery_id, park_context):
        return
    await deliver_run_outcome(
        store,
        interaction_id=interaction_id,
        result=end.result,
        delivery=delivery,
        run_delivery_id=end.run_delivery_id,
        candidates=candidates,
        deferred_binding=end.deferred_binding,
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
        await _resolve_live(store, interaction_id, park_context, drive_context, owed=False)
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


class RunDrivenElsewhereError(DriveInProgressError):
    """The answer was the last its run waited on, and another worker drives that run on.

    The platform knows the question alone, so the error names it in place of a thread and a step.
    """

    def __init__(self, interaction_id: str) -> None:
        """Name the question answered."""
        self.interaction_id = interaction_id
        RuntimeError.__init__(
            self, f"the answer to {interaction_id!r} is in and a drive of its run is in progress elsewhere"
        )


def _refuse_a_wait_on_nothing(interaction_id: str, result: Any) -> None:
    """Raise :class:`RunDrivenElsewhereError` where ``result`` leaves a waiting receiver no question to wait on."""
    if isinstance(result, ResumeBuffered) and not result.remaining_ids:
        raise RunDrivenElsewhereError(interaction_id)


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
    deferred_binding: DeferredBinding | None = None,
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
    * a live drive of the same step (``DriveInProgressError``, read by its type alone) turns the
      resume away: the record stands with its deadline moved one horizon on, nothing is delivered,
      the turn's held writes are left as they are, and it is logged at INFO; a live receiver reads
      the error;
    * a ``ResumeBuffered`` that names no id says the answers are all in and another worker drives the
      run on: a live receiver, with nothing to wait on, is turned away the same way
      (:class:`RunDrivenElsewhereError`); receiver-less, the run stays parked and that worker's drive
      delivers its end;
    * any other raise, a cancel included, delivers nothing and goes on, to a live receiver where there is
      one, whose due record is made due at once; receiver-less, the record stands at the backoff the
      reaper's claim gave it. The reaper then redelivers the answer with no receiver, which goes on from
      the end the drive recorded, or drives again where it recorded none;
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
    stage's refusal is a ``RunTerminalFailed`` handled as above. They and the deferred binding belong
    to the run that asked: the end of another run comes as a ``RunEnd``, takes neither and is delivered
    under that run's id (:func:`~tai42_skeleton.interactions.run_end.take_run_end`).

    A receiver-less drive of a run addressed to a thread holds the run's working signal for its
    whole body, and every drive first tells the signal the answer landed (``_state_resumed``).

    The due record is cleared only AFTER a terminal is delivered, so a transient delivery failure
    leaves it for the reaper. A live receiver settles the park turn's held writes right after that
    clear, by the receiver's turn (:func:`_resolve_live`); where the drive left a run that waits for its
    end untold (:func:`~tai42_skeleton.interactions.owed_delivery.owe_delivery`), the receiver is served all
    the same and its record is made due at once in place of cleared. Returns the inline receiver's outcome (or
    the non-terminal value); a receiver-less drive returns
    :data:`~tai42_contract.interactions.NO_RUN_RESULT`, its terminal delivered out of band.
    """
    drive_context = resumer_context if receives_outcome else park_context
    run_delivery_ctx: AbstractContextManager[Any] = (
        nullcontext()
        if receives_outcome
        else run_delivery(RunDelivery(run_delivery_id, delivery) if run_delivery_id is not None else None)
    )
    # Re-establish the run's deferred door binding around the resume drive, EXACTLY as the delivery
    # address is re-established above: so a run that asks AGAIN mid-drive re-captures the SAME per-run
    # binding onto the re-park (``resolve_async_continuation`` reads it off this scope), rather than
    # losing it — the generic resume tool carries no binding of its own. A park that stored none
    # withholds the one a live receiver's own door put in force. The final terminal applies it once,
    # keyed on the run it names.
    deferred_ctx = deferred_binding_scope(deferred_binding)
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
                    receives_outcome=receives_outcome,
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
            raised: _OwnedRaise | None = None
            untold = OwedDelivery()
            end = TakenEnd(None, run_delivery_id, deferred_binding)
            try:
                with (
                    run_delivery_ctx,
                    deferred_ctx,
                    drive_output_stages(output_stages),
                    answering_run(),
                    noting_owed_delivery(untold if receives_outcome else None),
                ):
                    result = await _run_continuation(
                        tool,
                        interaction_id,
                        answer,
                        park_asked_by,
                        answered_by=answered_by,
                        reply_to_medium_message_id=reply_to_medium_message_id,
                        params=params,
                    )
                    if receives_outcome:
                        _refuse_a_wait_on_nothing(interaction_id, result)
                    end = await take_run_end(
                        result,
                        run_delivery_id=run_delivery_id,
                        stages=output_stages,
                        deferred_binding=deferred_binding,
                    )
            except BaseException as exc:
                if not isinstance(exc, _OwnedRaise):
                    if not receives_outcome:
                        raise
                    await finish_after_failure(
                        make_due_now(store, interaction_id),
                        exc,
                        timeout_seconds=_DUE_NOW_TIMEOUT_SECONDS,
                        what=f"making the answer of interaction {interaction_id} due at once",
                    )
                if receives_outcome:
                    await _end_live_raise(
                        store,
                        exc,
                        interaction_id=interaction_id,
                        run_delivery_id=run_delivery_id,
                        park_context=park_context,
                        drive_context=drive_context,
                        owed=untold.owed,
                    )
                    raise
                raised = exc

            if raised is not None:
                await _end_receiverless_raise(
                    store,
                    raised,
                    interaction_id=interaction_id,
                    delivery=delivery,
                    run_delivery_id=run_delivery_id,
                    candidates=candidates,
                    park_context=park_context,
                )
                return NO_RUN_RESULT

            return await _deliver_drive_return(
                store,
                interaction_id=interaction_id,
                end=end,
                receives_outcome=receives_outcome,
                delivery=delivery,
                run_delivery_id=run_delivery_id,
                candidates=candidates,
                park_context=park_context,
                drive_context=drive_context,
                session=session,
                owed=untold.owed,
            )


async def _deliver_drive_return(
    store: InteractionStore,
    *,
    interaction_id: str,
    end: TakenEnd,
    receives_outcome: bool,
    delivery: _Delivery,
    run_delivery_id: str | None,
    candidates: SubjectCandidates | None,
    park_context: StateContext | None,
    drive_context: StateContext | None,
    session: str | None,
    owed: bool,
) -> Any:
    """Hand a drive's non-failing return on: a re-park stays parked, a live receiver takes it, else the ladder.

    A session's ask (``session`` set) names no run to deliver to: its continuation hands the end to its session,
    and the drive ends at its return.
    """
    result = end.result
    if session is not None:
        await clear_due(store, interaction_id)
        return result
    if is_nonterminal(result):
        await _stay_parked(
            store, interaction_id, park_context, drive_context, receives_outcome=receives_outcome, owed=owed
        )
        return result

    if receives_outcome:
        # A live inline receiver takes the run's outcome; nothing is fired. The run's deferred door
        # updates apply over the terminal output before the record is cleared.
        await apply_deferred_binding(end.deferred_binding, result)
        await _resolve_live(store, interaction_id, park_context, drive_context, owed=owed)
        return result

    await _deliver_receiverless_outcome(
        store,
        interaction_id=interaction_id,
        end=end,
        delivery=delivery,
        run_delivery_id=run_delivery_id,
        candidates=candidates,
        park_context=park_context,
    )
    return NO_RUN_RESULT
