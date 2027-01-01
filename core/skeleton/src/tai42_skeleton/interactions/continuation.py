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
slow-but-healthy drive the reaper laps) may tell the same end — so every ladder rung is
IDEMPOTENT, keyed by the run's per-run ``completion_id``: an address fire dedupes, a waiting
outcome writes once, and telling an end again is harmless.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Sequence
from contextlib import AbstractContextManager, AsyncExitStack, nullcontext
from functools import partial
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
    ParkRunTakenDownError,
    RunFailed,
    RunFollowUp,
    RunIdentityUnboundError,
    RunTerminalFailed,
    deferred_binding_scope,
    follow_up_scope,
)
from tai42_contract.ownership import RecordFrame
from tai42_contract.presets import PresetParkStages, preset_output_failed_outcome
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.tools import RunDelivery, run_delivery
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.interactions.park_drivers import ParkGiveUpFailure
from tai42_kit.interactions.park_index import DriveInProgressError
from tai42_kit.interactions.park_wait import give_up, raised_failure, unbound_failure
from tai42_kit.presets import PresetOutputError
from tai42_kit.utils.uncancellable_wait import finish_after_failure

from tai42_skeleton.authz.execution import bind_internal_identity
from tai42_skeleton.authz.refusals import IdentityBindError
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
    end_unbound_run,
    is_nonterminal,
    named_run,
    start_follow_up,
)
from tai42_skeleton.interactions.drive_end import completing_owed_kills
from tai42_skeleton.interactions.live_receiver import (
    end_live_raise,
    read_taken_run,
    resolve_live,
    serving_receiver,
    turn_away_where_handed_off,
)
from tai42_skeleton.interactions.owed_delivery import OwedDelivery, noting_owed_delivery
from tai42_skeleton.interactions.park_turn_writes import (
    finish_turn_writes_unmade,
    held_turn,
    park_turn_writes,
)
from tai42_skeleton.interactions.received_run import ReceivedRun, TakenRun
from tai42_skeleton.interactions.run_completion import (
    apply_deferred_binding,
    run_completion_id,
)
from tai42_skeleton.interactions.run_end import TakenEnd, answering_run, take_run_end
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.tools.output_stages import apply_output_stages
from tai42_skeleton.tools.run_value import tool_run_value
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
    taken: TakenRun | None,
) -> None:
    """Leave a non-terminal step parked: nothing is delivered and the due record is cleared.

    Receiver-less, the writes the park context's turn held for its reply are parked first, since no
    record lands to park them; a live receiver resolves the park (:func:`resolve_live`), and its own
    turn lands and parks what it then holds.
    """
    if receives_outcome:
        await resolve_live(store, interaction_id, park_context, drive_context, owed=owed, taken=taken)
        return
    await park_turn_writes(park_context, interaction_id)
    await clear_due(store, interaction_id)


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
            ask_result = await apply_output_stages(stages.answer, ask_result)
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
        raise raised_failure(result)
    return result


def giveup_drive_value(tool: str, handled: Any) -> Any:
    """What a give-up returned as the value a drive of the park through its continuation ``tool`` returns.

    A drive's value is what ``run_tool`` returns for ``tool``; a give-up's never passes ``run_tool``, so it takes the
    same :func:`tool_run_value` here, and a value a drive would refuse raises the same
    :class:`~tai42_skeleton.tools.run_value.ToolResultEncodingError`. A ``RunFailed`` is the run's failure, read by
    type, and passes as it is.
    """
    if isinstance(handled, RunFailed):
        return handled
    return tool_run_value(tool, handled)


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

    The ticket is the question's run's; the failure goes out under the id of the run it names. A run whose identity
    was refused fires nothing (:func:`end_unbound_run`).
    """
    if not await ticket_stands(store, interaction_id, run_delivery_id, park_context):
        return
    ended = failure.run_delivery_id or run_delivery_id
    if isinstance(failure, _UnboundRunError):
        await end_unbound_run(
            store,
            interaction_id=interaction_id,
            refusal=failure.refusal,
            run_delivery_id=ended,
            candidates=candidates,
            park_context=park_context,
        )
    else:
        await deliver_terminal(
            store,
            interaction_id=interaction_id,
            outcome=failure.outcome,
            status=PARK_COMPLETION_FAILED,
            delivery=delivery,
            run_delivery_id=ended,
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
        follow_up=end.follow_up,
    )
    await clear_due(store, interaction_id)


class _UnboundRunError(RunTerminalFailed):
    """The failed end of a run whose identity was refused as its question was answered; ``refusal`` says why."""

    def __init__(self, refusal: IdentityBindError, run_delivery_id: str | None) -> None:
        """Keep the refusal, and the id of the run that ends where its driver named one."""
        super().__init__({}, run_delivery_id=run_delivery_id)
        self.refusal = refusal


async def _give_up_unbound_run(interaction_id: str, refusal: IdentityBindError) -> Any:
    """Give up the park of a question whose identity was refused, through the driver that holds it.

    The run cannot go on, so its park is given up with the refusal, and each run that waits for it is told and goes on
    or ends in its own frame. Returns the park signal where the end was one of theirs to take; else, no driver holding
    the park included, the run's failed end is raised.
    """
    failure = unbound_failure(RunIdentityUnboundError(str(refusal)), answer_abandoned=False)
    handled = await give_up(interaction_id, failure)
    if is_nonterminal(handled):
        return handled
    raise _UnboundRunError(refusal, named_run(handled))


async def _drives_end(
    drive: Awaitable[Any],
    received: ReceivedRun,
    *,
    interaction_id: str,
    run_delivery_id: str | None,
    receives_outcome: bool,
    stages: PresetParkStages | None,
    deferred_binding: DeferredBinding | None,
    follow_up: RunFollowUp | None,
) -> TakenEnd:
    """What ``drive`` comes to: what was taken for its receiver, else its own return, shaped (:func:`take_run_end`).

    What was taken (:mod:`~tai42_skeleton.interactions.received_run`) stands in place of a failure ``drive`` raised
    too: that of the call answered, which the run that waited for it went on from.
    """
    result: Any = None
    try:
        result = await drive
    except RunTerminalFailed:
        if received.taken is None:
            raise
    if received.taken is not None:
        return read_taken_run(received, received.taken)
    if receives_outcome:
        turn_away_where_handed_off(interaction_id, result)
    return await take_run_end(
        result,
        run_delivery_id=run_delivery_id,
        stages=stages,
        deferred_binding=deferred_binding,
        follow_up=follow_up,
    )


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
    record_frames: Sequence[RecordFrame] = (),
    follow_up: RunFollowUp | None = None,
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
    * a session's ask (``session`` set) delivers nothing: its continuation handed the end to its session. Where the
      session's identity is refused it hands it all the same, as the platform's own: the end is the session's to act on;
    * a terminal WITH a live inline receiver is RETURNED to it, nothing is fired. Where the question is nested in
      runs that wait and the receiver is no run of a chained call itself, what it reads, an end, a failure or a next
      wait, is that of the outermost of them that was told
      (:mod:`~tai42_skeleton.interactions.received_run`), with neither the question's stages nor its deferred binding
      applied; an end it never came to read goes to that run's door
      (:func:`~tai42_skeleton.interactions.live_receiver.serving_receiver`);
    * a terminal WITHOUT a receiver runs the ladder (``deliver_terminal``: fire the address, else
      subject-track, else drop);
    * a ``RunTerminalFailed`` is a TERMINAL to deliver FAILED — with a live receiver it clears the
      due record and propagates; without one it delivers FAILED through the ladder, its ``outcome``
      the opaque payload the delivery carries whole;
    * a live drive of the same step (``DriveInProgressError``, read by its type alone) turns the
      resume away: the record stands with its deadline moved one horizon on, nothing is delivered,
      the turn's held writes are left as they are, and it is logged at INFO; a live receiver reads
      the error;
    * a ``ResumeHandedOff`` says this resume has no end to deliver, another worker driving the run on
      for one: a live receiver, with nothing to wait on, is turned away the same way
      (:class:`~tai42_skeleton.interactions.live_receiver.RunDrivenElsewhereError`); receiver-less,
      nothing is delivered, as for a re-park;
    * any other raise, a cancel included, delivers nothing of this run and goes on, to a live receiver where
      there is one, whose due record is made due at once; receiver-less, the record stands at the backoff the
      reaper's claim gave it. The reaper then redelivers the answer with no receiver, which tells the end
      the drive recorded, drives the run where its drive had not begun, and ends it where it had;
    * a park identity the builder refuses (:class:`IdentityBindError`) runs nothing of the run, which ends failed as
      any run does: its driver ends its park and the runs that wait for it are told (:func:`_give_up_unbound_run`). A
      live receiver that reads none of theirs is raised the refusal; receiver-less nothing is fired to the run's
      address. Any other fault of the bind is a plain raise.

    A non-failing RETURN is always a SUCCESS (a failure is the ``RunTerminalFailed`` raise, never a
    returned status-keyed value), so a delivered terminal carries ``PARK_COMPLETION_SUCCEEDED``
    without any inspection of the returned value.

    ``record_frames`` are the records the park's run is dispatched under, in force around the drive and the delivery.
    ``follow_up`` is what follows the run's own end: a question asked mid-drive keeps it, and it is started once the
    run's good end is delivered or handed to its receiver, never on a re-park or a failure
    (:func:`~tai42_skeleton.interactions.delivery_ladder.start_follow_up`).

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

    A receiver-less drive of a run whose delivery names a route and an address holds the run's working
    signal for its whole body, and every drive first tells the signal the answer landed (``_state_resumed``).

    The due record is cleared only AFTER a terminal is delivered, so a transient delivery failure
    leaves it for the reaper. A live receiver settles the park turn's held writes right after that
    clear, by the receiver's turn (:func:`~tai42_skeleton.interactions.live_receiver.resolve_live`);
    where the drive left a run that waits for its end untold
    (:func:`~tai42_skeleton.interactions.owed_delivery.owe_delivery`), the receiver is served all the same and
    its record is made due at once in place of cleared. Returns the inline receiver's outcome (or the
    non-terminal value); a receiver-less drive returns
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
    answers = delivery.context or {} if delivery is not None else {}
    route_name, client_address = answers.get("route_name"), answers.get("client_address")
    signal_ctx: AbstractContextManager[None] = (
        nullcontext()
        if receives_outcome or run_delivery_id is None or route_name is None or client_address is None
        else working_signal.hold(
            run_completion_id(run_delivery_id), route_name=route_name, client_address=client_address
        )
    )
    async with (
        serving_receiver(store, interaction_id, receives_outcome=receives_outcome) as received,
        completing_owed_kills(store, run_delivery_id),
        AsyncExitStack() as frame,
    ):
        park_scope = partial(
            continuation_scope,
            identity,
            fingerprint,
            interaction_id,
            drive_context,
            caller_ask_landing,
            chain_keys,
            record_frames,
            receives_outcome=receives_outcome,
        )
        refusal: IdentityBindError | None = None
        try:
            await frame.enter_async_context(park_scope())
        except IdentityBindError as exc:
            refusal = exc
            await frame.enter_async_context(park_scope(unbound=True))
            if session is not None:
                await frame.enter_async_context(bind_internal_identity())
        with signal_ctx:
            await _state_resumed(
                store,
                interaction_id=interaction_id,
                run_delivery_id=run_delivery_id,
                receives_outcome=receives_outcome,
            )
            raised: _OwnedRaise | None = None
            untold = OwedDelivery()
            end = TakenEnd(None, run_delivery_id, deferred_binding, follow_up)
            try:
                with (
                    run_delivery_ctx,
                    deferred_ctx,
                    follow_up_scope(follow_up),
                    drive_output_stages(output_stages),
                    answering_run(),
                    noting_owed_delivery(untold if receives_outcome else None),
                ):
                    end = await _drives_end(
                        _run_continuation(
                            tool,
                            interaction_id,
                            answer,
                            park_asked_by,
                            answered_by=answered_by,
                            reply_to_medium_message_id=reply_to_medium_message_id,
                            params=params,
                        )
                        if refusal is None or session is not None
                        else _give_up_unbound_run(interaction_id, refusal),
                        received,
                        interaction_id=interaction_id,
                        run_delivery_id=run_delivery_id,
                        receives_outcome=receives_outcome,
                        stages=output_stages,
                        deferred_binding=deferred_binding,
                        follow_up=follow_up,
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
                    await end_live_raise(
                        store,
                        exc,
                        interaction_id=interaction_id,
                        run_delivery_id=run_delivery_id,
                        park_context=park_context,
                        drive_context=drive_context,
                        owed=untold.owed,
                        taken=received.taken,
                    )
                    if isinstance(exc, _UnboundRunError):
                        raise exc.refusal from None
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
                taken=received.taken,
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
    taken: TakenRun | None,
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
            store,
            interaction_id,
            park_context,
            drive_context,
            receives_outcome=receives_outcome,
            owed=owed,
            taken=taken,
        )
        return result

    if receives_outcome:
        # A live inline receiver takes the run's outcome; nothing is fired. The run's deferred door
        # updates apply over the terminal output and what follows it starts before the record is cleared.
        await apply_deferred_binding(end.deferred_binding, result)
        await start_follow_up(end.follow_up, result)
        await resolve_live(store, interaction_id, park_context, drive_context, owed=owed, taken=taken)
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
