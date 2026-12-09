"""Select and run the route's target (tool / agent / manual / pairing).

Builds the completed record the transition persists.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, NamedTuple

from tai42_contract.conversations import (
    ConversationRoute,
    ConversationTurnRef,
    Person,
    reset_conversation_turn,
    set_conversation_turn,
)
from tai42_contract.interactions import LocationElement, MediaItem

from tai42_skeleton.conversations import cache, working_signal
from tai42_skeleton.conversations.mode import effective_mode, supports_thread_append
from tai42_skeleton.conversations.models import ConversationRecord, MemoryAppended
from tai42_skeleton.conversations.pairing import Passthrough, classify
from tai42_skeleton.conversations.persons import PersonErasingError
from tai42_skeleton.conversations.thread_ids import person_id_of
from tai42_skeleton.conversations.turn import accessors, agent_turn, pairing, tool_turn
from tai42_skeleton.conversations.turn.context import _conversation_attribution, _conversation_state_context
from tai42_skeleton.conversations.turn.failed_turn import announce_failed_turn
from tai42_skeleton.conversations.turn.outcome import _SilentOutcome, _tool_error, _ToolOutcome
from tai42_skeleton.conversations.turn.record import _outcome_record
from tai42_skeleton.conversations.turn.reply_window import read_turn_reply_window
from tai42_skeleton.conversations.turn.routing import _Multichannel
from tai42_skeleton.conversations.turn.unseen import ThreadUnseen, read_unseen
from tai42_skeleton.states.context import state_context
from tai42_skeleton.tools.attribution import run_attribution

if TYPE_CHECKING:
    from tai42_skeleton.conversations.models import MemoryRole, TargetAction
    from tai42_skeleton.conversations.turn.overlap import Batch

logger = logging.getLogger("tai42_skeleton.conversations.turn")


class _TargetTurn(NamedTuple):
    """A target turn's outcome and the facts its record keeps.

    What its visit did with the target, and the ids its unseen read left pending (``None`` when it
    made no unseen read).
    """

    outcome: _ToolOutcome
    target_action: TargetAction
    unseen_pending: list[str] | None


async def _target_outcome(
    route: ConversationRoute,
    intake: ConversationRecord,
    text: str,
    batch: Batch,
    person: Person | None = None,
    params: dict[str, str] | None = None,
    form: dict[str, Any] | None = None,
    form_tag: str | None = None,
    attachments: list[MediaItem] | None = None,
    location: LocationElement | None = None,
) -> _TargetTurn:
    """The route's TARGET turn as an outcome: a tool dispatch (which may be silent) or an agent run.

    Returned with what the turn's visit did with the target — the record's ``target_action``
    (``"none"`` on every return here that runs no target) — and the ids the unseen read listed still
    pending, the record's ``unseen_pending`` (``None`` when no read was made or it failed).

    An agent run is always answered/error. The single dispatch both the plain and the
    multichannel paths route ordinary text to. ``person``, ``params``, ``form`` (the structured
    inbound submission), ``form_tag`` (the caller-set opaque per-send tag that rode back with it),
    ``attachments`` (the participant's media) and ``location`` reach only the tool
    payload; the agent branch ignores them all — an agent target reads the rendered TEXT
    only, so a form-/media-unaware agent still sees the whole turn.

    A thread whose effective mode is ``manual`` runs NO target turn: this is where the
    suppression lives, so a pairing turn — dispatched on its own path, never through here —
    stays live and a first-contact greeting still prepends onto the silent outcome. The
    suppressed turn records ``target_action="none"``, so the next turn the target runs reads it in
    its ``turn.unseen``.

    The thread's unseen (:func:`read_unseen`) is read HERE, once per tool or agent turn, without
    the turn's own batch; it rides the payload's ``turn`` block. An agent target that HOLDS thread
    memory (``supports_thread_append``) is caught up first: the unseen's
    :meth:`~ThreadUnseen.memory_lines` are appended to its thread in one call before its run, and
    the turn's record keeps which lines it appended (``memory_appended``). A failed read, a failed
    append or a failed write of those lines runs no target: it is logged and the turn takes the
    recorded client-safe ``error`` outcome.

    The run's generic attribution is deposited HERE — the single seam both the tool and
    agent target turns route through — so whichever run chokepoint the target reaches (the
    tool ``run_tool`` seam or the agent ``drive_live_caller_astream`` seam) stamps its
    trace with this conversation's identity. tai42 stays consumer-agnostic: it deposits only
    generic dimensions (a person-or-address user, the resolved thread as session, the
    route as a tag, the channel/our_identity as metadata) and interprets none of them.

    The ambient :class:`ConversationTurnRef` is deposited around this whole seam — the manual,
    tool and agent branches alike — so any code running inside the turn, at any depth
    (contextvars propagate into the engine's fan-out), can learn which turn it serves and read
    the pending seam with the turn's lead ``message_id``.

    The pair's reply window is read HERE, once per tool or agent turn
    (:func:`read_turn_reply_window` over the record's channel, our identity and client address),
    and rides the payload's ``turn`` block. A failed read runs no target: it is logged and the
    turn takes the recorded client-safe ``error`` outcome.

    The working-on-it loop starts HERE, once a target will run: a queued turn and a turn in a
    manual-mode thread show no indicator.
    """
    turn_token = set_conversation_turn(
        ConversationTurnRef(thread_id=intake.thread_id, message_id=batch.lead.message_id, route_name=route.route_name)
    )
    try:
        if await effective_mode(route, intake.thread_id) == "manual":
            return _TargetTurn(_SilentOutcome(), "none", None)
        try:
            unseen = await read_unseen(
                route.route_name,
                intake.thread_id,
                target=(route.target_kind, route.target_name),
                skip=frozenset(record.message_id for record in [*batch.members, *batch.superseded]),
                after=batch.newest,
            )
        except Exception as exc:
            # No turn runs without what the participant saw since the target's last turn.
            logger.exception(
                "conversations: reading the unseen of thread %r on route %r failed with %s",
                intake.thread_id,
                route.route_name,
                type(exc).__name__,
            )
            return _TargetTurn(_tool_error(f"unseen read failed ({type(exc).__name__})"), "none", None)
        pending = unseen.pending_ids
        try:
            window = await read_turn_reply_window(intake.channel, intake.our_identity, intake.client_address)
        except Exception as exc:
            # No turn runs with a guessed window: a failed read is the recorded client-safe error
            # outcome, its detail value-free (the exception class only) and the fault logged whole.
            logger.exception(
                "conversations: reading the reply window for route %r failed with %s",
                route.route_name,
                type(exc).__name__,
            )
            return _TargetTurn(_tool_error(f"reply window read failed ({type(exc).__name__})"), "none", pending)
        # The route's optional door state binding, read once for whichever target turn runs.
        target_config = await cache.get_conversations_manager().target_configs.get(route.target_kind, route.target_name)
        state_binding = target_config.state_binding if target_config is not None else None
        if route.target_kind == "agent":
            refused = await _catch_up_agent_memory(route, intake, unseen)
            if refused is not None:
                return _TargetTurn(refused, "none", pending)
        attribution = _conversation_attribution(route, intake, person)
        context = _conversation_state_context(route, intake, person, actor=attribution.user_id)
        working_signal.start_turn(intake)
        with run_attribution(attribution), state_context(context):
            if route.target_kind == "tool":
                outcome, action = await tool_turn._run_tool_turn(
                    route,
                    text,
                    intake.thread_id,
                    intake.client_address,
                    person,
                    params,
                    form,
                    form_tag,
                    attachments,
                    location,
                    record=intake,
                    batch=batch,
                    reply_window=window,
                    unseen=unseen,
                    state_binding=state_binding,
                )
                return _TargetTurn(outcome, action, pending)
            outcome, action = await agent_turn._run_agent_turn(
                route,
                text,
                intake.thread_id,
                intake.client_address,
                record=intake,
                batch=batch,
                person=person,
                params=params,
                form=form,
                form_tag=form_tag,
                attachments=attachments,
                location=location,
                reply_window=window,
                unseen=unseen,
                state_binding=state_binding,
            )
            return _TargetTurn(outcome, action, pending)
    finally:
        reset_conversation_turn(turn_token)


async def _catch_up_agent_memory(
    route: ConversationRoute, intake: ConversationRecord, unseen: ThreadUnseen
) -> _ToolOutcome | None:
    """Append the unseen's thread messages to a memory-holding agent target, once, before its run.

    A memoryless agent (leaves the ``append_thread_messages`` default), an unregistered agent and an
    unseen with nothing to add append nothing and write nothing. When the append returns, the
    intake's record keeps the ``(record id, role)`` lines it appended and the agent whose memory took
    them (``memory_appended``): a later turn of that agent owes none of them again. ``None`` when the
    agent may run; a failed append or a failed write is the client-safe ``error`` outcome the turn
    takes instead, never a run on a memory missing what the participant saw.
    """
    agent = accessors._agent_registry().get(route.target_name)
    if agent is None or not supports_thread_append(agent):
        return None
    lines = unseen.memory_lines()
    if not lines:
        return None
    try:
        await agent.append_thread_messages(thread_id=intake.thread_id, messages=[line.message for line in lines])
    except Exception as exc:
        logger.exception(
            "conversations: appending the unseen of thread %r to agent %r on route %r failed with %s",
            intake.thread_id,
            route.target_name,
            route.route_name,
            type(exc).__name__,
        )
        return _tool_error(f"memory append failed ({type(exc).__name__})")
    appended: dict[str, list[MemoryRole]] = {}
    for line in lines:
        appended.setdefault(line.record_id, []).append(line.role)
    stamp = MemoryAppended(target_kind=route.target_kind, target_name=route.target_name, lines=appended)
    try:
        await cache.get_conversations_manager().records.mark_memory_appended(intake.message_id, stamp)
    except Exception as exc:
        # The append landed: the next turn appends these lines again, a duplicate over a loss.
        logger.exception(
            "conversations: recording the memory lines of record %r on route %r failed with %s",
            intake.message_id,
            route.route_name,
            type(exc).__name__,
        )
        return _tool_error(f"memory stamp failed ({type(exc).__name__})")
    return None


async def _resolve_event_person(
    route: ConversationRoute, intake: ConversationRecord, multichannel: _Multichannel | None
) -> Person | None:
    """The EXISTING person an event turn carries in its tool payload, resolved READ-ONLY.

    A linked-person thread (``bridge:@person:{id}``) names it by id, otherwise a multichannel
    route reads it by the sending address. An event NEVER mints identity, so a thread with no
    such person carries no person fields — exactly like a plain, non-multichannel thread.
    """
    person_id = person_id_of(intake.thread_id)
    if person_id is not None:
        return await cache.get_conversations_manager().persons.get_by_id(person_id)
    if multichannel is None:
        return None
    return await cache.get_conversations_manager().persons.get_person(
        multichannel.target,
        door=multichannel.door,
        channel=multichannel.channel,
        our_identity=multichannel.our_identity,
        address=multichannel.address,
    )


async def _resolve_turn_record(
    *,
    route: ConversationRoute,
    intake: ConversationRecord,
    text: str,
    batch: Batch,
    multichannel: _Multichannel | None = None,
    params: dict[str, str] | None = None,
    form: dict[str, Any] | None = None,
    form_tag: str | None = None,
    attachments: list[MediaItem] | None = None,
    location: LocationElement | None = None,
) -> tuple[ConversationRecord, str | None]:
    """Run the route's target (or a pairing turn) and build the completed record the transition persists.

    Returns ``(record, owed_greeting_thread_id)``: the completed record, and the thread whose owed
    first-contact greeting :func:`_persist_completed` must BURN once this record's guarded persist
    succeeds (``None`` when the turn carries no owed greeting to burn). Both callers — the plain
    :func:`_complete_turn` and ``schedule._run``'s cancel split — thread that value through to the
    persist, so the greeting is burned only after the record durably lands.

    With ``multichannel`` off this is byte-identical to the target turn.
    With it on, the canonical per-accept order runs at the HEAD of this scheduled
    execution — AFTER the door's terminal admission write: ``ensure_provisional`` (the sole
    person WRITE, keying the first-contact greeting and the redeem's own side) → classify
    → dispatch to the pairing turn or the target — and a due first-contact greeting is parked
    as owed the moment its person is created and prepended by the first turn on the thread that
    delivers a reply, so a greeting whose turn is superseded or cancelled before it delivers rides
    the successor turn instead of being dropped. ``params`` and ``form`` reach only a
    tool target's payload; a pairing turn ignores them. ``classify`` runs on the rendered
    TEXT (the commands match only the whole trimmed message, so a form's label:value lines
    can never classify as a command).

    An EVENT turn takes its own branch first: it resolves any existing person READ-ONLY
    (:func:`_resolve_event_person`) and carries the person fields into the tool payload exactly
    as a message turn would, but runs NONE of the person-WRITE path — no provisional mint, no
    greeting, no classify — because a structured event has no human sender to admit.
    """
    if intake.inbound_kind == "event":
        person = await _resolve_event_person(route, intake, multichannel)
        turn = await _target_outcome(route, intake, text, batch, person, params, form, form_tag)
        return _turn_record(intake, route, turn), None

    if multichannel is None:
        turn = await _target_outcome(
            route,
            intake,
            text,
            batch,
            params=params,
            form=form,
            form_tag=form_tag,
            attachments=attachments,
            location=location,
        )
        return _turn_record(intake, route, turn), None

    try:
        person, created = await cache.get_conversations_manager().persons.ensure_provisional(
            multichannel.target, multichannel.address_row(), locale=intake.inbound_locale
        )
    except PersonErasingError as exc:
        # The sender's person is being erased: the turn takes the error outcome with the refusal
        # as its detail. Sent again after the erase, the address starts a fresh person.
        logger.warning("conversations: turn on route %r refused: %s", route.route_name, exc)
        return _turn_record(intake, route, _TargetTurn(_tool_error(str(exc)), "none", None)), None
    greeting_code = await pairing._mint_and_owe_greeting(multichannel, intake.thread_id) if created else None
    action = classify(text)
    if isinstance(action, Passthrough):
        turn = await _target_outcome(route, intake, text, batch, person, params, form, form_tag, attachments, location)
    else:
        # ``greeting_code`` is the greeting's already-minted code, if any: a first-contact
        # ``/link`` reuses it rather than minting a SECOND code that rotation would delete,
        # leaving the greeting carrying a now-dead code (a Redeem/Unlink ignore it).
        outcome = await pairing._run_pairing_turn(multichannel, person, action, greeting_code, route)
        turn = _TargetTurn(outcome, "none", None)
    outcome, owed_greeting_thread_id = await pairing._deliver_with_owed_greeting(intake.thread_id, turn.outcome)
    return _turn_record(intake, route, turn._replace(outcome=outcome)), owed_greeting_thread_id


def _turn_record(intake: ConversationRecord, route: ConversationRoute, turn: _TargetTurn) -> ConversationRecord:
    """``intake`` completed with ``turn``: its outcome and the facts of the turn ran against ``route``'s target."""
    return _outcome_record(
        intake,
        turn.outcome,
        route,
        target_action=turn.target_action,
        target=(route.target_kind, route.target_name),
        unseen_pending=turn.unseen_pending,
    )


async def _complete_turn(
    *,
    route: ConversationRoute,
    intake: ConversationRecord,
    text: str,
    batch: Batch,
    multichannel: _Multichannel | None = None,
    params: dict[str, str] | None = None,
    form: dict[str, Any] | None = None,
    form_tag: str | None = None,
    attachments: list[MediaItem] | None = None,
    location: LocationElement | None = None,
) -> ConversationRecord:
    """Run the turn and move its intake record to its outcome (persist before send).

    The run (:func:`_resolve_turn_record`) and the persist (:func:`_persist_completed`) as one
    call — the seam a plain (non-cancel) scheduled turn drives. A ``running="cancel"`` turn splits
    the two so the outcome write happens OUTSIDE the cancel watcher (see ``schedule._run``), and a
    supersede can never orphan an answered record between the write and the watcher's teardown.
    Delivery is the caller's to spawn.
    """
    completed, owed_greeting_thread_id = await _resolve_turn_record(
        route=route,
        intake=intake,
        text=text,
        batch=batch,
        multichannel=multichannel,
        params=params,
        form=form,
        form_tag=form_tag,
        attachments=attachments,
        location=location,
    )
    return await _persist_completed(completed, intake.message_id, owed_greeting_thread_id=owed_greeting_thread_id)


async def _persist_completed(
    completed: ConversationRecord, message_id: str, *, owed_greeting_thread_id: str | None = None
) -> ConversationRecord:
    """Move a completed turn's record to its outcome, guarded on it still being at intake.

    A produced line goes to ``pending_delivery``; a channel-door turn that sends nothing (a
    silent tool turn, a failure owed no line) goes straight to terminal ``silent``; a turn the
    target yielded (:class:`_SupersededOutcome`) goes to its door's ``superseded`` outcome (a
    channel-door yielded turn moves straight to its terminal ``superseded`` state; the API-door
    split sits at ``pending_delivery`` and takes the ``complete_turn`` branch). The transition
    is guarded on the record still being at intake, so a turn finishing after a re-drive
    resolved its record raises rather than overwriting the outcome the client was given. A failed
    turn is announced (:func:`announce_failed_turn`) only once its guarded persist landed.

    ``owed_greeting_thread_id`` (set by :func:`_resolve_turn_record` when this record delivers a
    first-contact greeting) names the thread whose owed greeting is BURNED — but only after the
    guarded persist SUCCEEDED. A persist that lost the guard raises before the burn, so the greeting
    stays owed and rides the successor turn; a worker that dies between the persist and the burn
    leaves it owed too, so the next delivering turn re-delivers it once (the crash-window trade for
    never dropping it).
    """
    store = cache.get_conversations_manager().records
    outcome = await store.complete_record(completed)
    if outcome != 1:
        raise RuntimeError(
            f"conversations: record {message_id} is no longer at intake "
            f"(complete_record answered {outcome} for a {completed.delivery_status.value!r} outcome); its outcome "
            "was resolved elsewhere and this turn's outcome is discarded"
        )
    await announce_failed_turn(completed)
    if owed_greeting_thread_id is not None:
        await store.burn_owed_greeting(owed_greeting_thread_id)
    return completed
