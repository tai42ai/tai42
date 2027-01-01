"""Select and run the route's target (tool / agent / session / manual / pairing).

Builds the completed record the transition persists. The target kinds fork here:

* ``tool`` — the turn runs the tool in process and its outcome is the record's: the reply, a failure's line, or
  nothing for a designed silence, a parked run delivering later through the tool completion; a bind refusal (the key,
  the route disabled) owes the sender the ``unavailable`` line, as every kind's does.
* ``agent`` (an agent template) and ``session`` — the turn delivers the message as an input of a session (the
  address's, opened on its first message, for a template; the one named, for a session) and the record names that
  session and takes no reply: the session's holder runs the route's turn around its own
  (:mod:`~tai42_skeleton.conversations.route_turn`) and sends its replies, its dropped input's line and the line of
  a turn with no reply to the address in its one send order; a turn stopped before its agent ran is owed no line. A
  refusal before the session took the message is the record's failed turn, answered from the catalogue.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, NamedTuple

from tai42_contract.conversations import (
    ConversationRoute,
    ConversationTurnRef,
    Person,
    door_channel,
    reset_conversation_turn,
    set_conversation_turn,
)
from tai42_contract.interactions import LocationElement, MediaItem
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.conversations import cache, manual_inbound, working_signal
from tai42_skeleton.conversations.language import conversation_locales
from tai42_skeleton.conversations.mode import effective_mode
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.pairing import Passthrough, classify
from tai42_skeleton.conversations.persons import PersonErasingError
from tai42_skeleton.conversations.session_taken import SessionTaken
from tai42_skeleton.conversations.turn import pairing, session_turn, tool_turn
from tai42_skeleton.conversations.turn.answer_media import write_answer
from tai42_skeleton.conversations.turn.context import _conversation_attribution, _conversation_state_context
from tai42_skeleton.conversations.turn.failed_turn import announce_failed_turn
from tai42_skeleton.conversations.turn.outcome import _FailedOutcome, _SilentOutcome, _tool_error, _ToolOutcome
from tai42_skeleton.conversations.turn.record import _outcome_record
from tai42_skeleton.conversations.turn.reply_window import read_turn_reply_window
from tai42_skeleton.conversations.turn.route_identity import route_turn_principal
from tai42_skeleton.conversations.turn.routing import _Multichannel, _resolve_existing_person
from tai42_skeleton.conversations.turn.unseen import read_unseen
from tai42_skeleton.states.context import state_context
from tai42_skeleton.tools.attribution import run_attribution

if TYPE_CHECKING:
    from tai42_skeleton.conversations.models import TargetAction, TurnTarget
    from tai42_skeleton.conversations.turn.overlap import Batch

logger = logging.getLogger("tai42_skeleton.conversations.turn")


class _TargetTurn(NamedTuple):
    """A target turn's outcome and the facts its record keeps.

    What its visit did with the target, the ids its unseen read left pending (``None`` when it
    made no unseen read), and the target it ran against: the route's, or the session that took
    the message.
    """

    outcome: _ToolOutcome
    target_action: TargetAction
    unseen_pending: list[str] | None
    target: TurnTarget


def _route_target(route: ConversationRoute) -> TurnTarget:
    return route.target_kind, route.target_name


@contextmanager
def _target_running(
    route: ConversationRoute, intake: ConversationRecord, person: Person | None, locales: tuple[str, ...]
) -> Iterator[None]:
    """The target's run scope: the turn's attribution and state context deposited, the working-on-it loop started."""
    attribution = _conversation_attribution(route, intake, person)
    context = _conversation_state_context(route, intake, person, locales=locales, actor=attribution.user_id)
    working_signal.start_turn(intake, route)
    with run_attribution(attribution), state_context(context):
        yield


async def _target_outcome(
    route: ConversationRoute,
    intake: ConversationRecord,
    text: str,
    batch: Batch,
    locales: tuple[str, ...],
    person: Person | None = None,
    params: dict[str, str] | None = None,
    form: dict[str, Any] | None = None,
    form_tag: str | None = None,
    attachments: list[MediaItem] | None = None,
    location: LocationElement | None = None,
) -> _TargetTurn:
    """The route's TARGET turn as an outcome: a tool dispatch (which may be silent) or a session's input.

    Returned with what the turn's visit did with the target — the record's ``target_action``
    (``"none"`` on every return here that runs no target) — and the ids the unseen read listed still
    pending, the record's ``unseen_pending`` (``None`` when no read was made or it failed).

    The single dispatch both the plain and the multichannel paths route ordinary text to. ``person``, ``params``,
    ``form`` (the structured inbound submission), ``form_tag`` (the caller-set opaque per-send tag that rode back with
    it) and ``location`` reach the tool payload from here; a session's input carries the rendered TEXT and the
    ``attachments``, so a form-unaware session still reads the whole turn, and its route's start program reads them
    from the record.

    A thread whose effective mode is ``manual`` runs NO target turn — no tool dispatch, no session input — and
    produces no reply: the outcome is silent (terminal on the channel door, a delivered marker on the api door). This
    is where the suppression lives, so a pairing turn — dispatched on its own path, never through here — stays live
    and a first-contact greeting still prepends onto the silent outcome. The suppressed turn records
    ``target_action="none"``, so the next turn a tool target runs reads it in its ``turn.unseen``, and announces on
    ``conversations_inbound_manual`` each record it carries that was not accepted in manual mode: one that was is
    announced at its accept.

    The run's generic attribution is deposited HERE — the single seam every target turn routes
    through — so the run chokepoint the target reaches stamps its trace with this
    conversation's identity. tai42 stays consumer-agnostic: it deposits only
    generic dimensions (a person-or-address user, the resolved thread as session, the
    route as a tag, the channel/our_identity as metadata) and interprets none of them.

    The ambient :class:`ConversationTurnRef` is deposited around this whole seam — the manual,
    tool and session branches alike — so any code running inside the turn, at any depth
    (contextvars propagate into the engine's fan-out), can learn which turn it serves and read
    the pending seam with the turn's lead ``message_id``.

    A ``tool`` target's turn reads the thread's unseen (:func:`read_unseen`, without the turn's
    own batch) and the pair's reply window (:func:`read_turn_reply_window` over the record's channel,
    our identity and client address), each once, into the payload's ``turn`` block; a failed read runs
    no tool: it is logged and the turn takes the recorded client-safe ``error`` outcome. A session's
    turn reads its unseen in its holder, right before it runs.

    The working-on-it loop starts once a target will run: a queued turn, a turn in a manual-mode
    thread and a failed read show no indicator.

    A message a session took records that session as its target, ``target_action`` ``"none"`` and its reply
    pending: the session's holder marks it ``"started"`` when its turn is handed the message.
    """
    turn_token = set_conversation_turn(
        ConversationTurnRef(message_id=batch.lead.message_id, route_name=route.route_name)
    )
    try:
        if await effective_mode(route, intake.thread_id) == "manual":
            for record in (*batch.superseded, *batch.members):
                if record.inbound_mode != "manual":
                    manual_inbound.announce_manual_inbound(route, record)
            return _TargetTurn(_SilentOutcome(), "none", None, _route_target(route))
        if route.target_kind != "tool":
            with _target_running(route, intake, person, locales):
                delivered = await session_turn._run_session_turn(route, text, record=intake, attachments=attachments)
            if isinstance(delivered, SessionTaken):
                return _TargetTurn(delivered.outcome, "none", None, ("session", delivered.session_id))
            return _TargetTurn(delivered, "none", None, _route_target(route))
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
            return _TargetTurn(
                _tool_error(f"unseen read failed ({type(exc).__name__})"), "none", None, _route_target(route)
            )
        pending = unseen.pending_ids
        try:
            window = await read_turn_reply_window(door_channel(intake.door), intake.our_identity, intake.client_address)
        except Exception as exc:
            # No turn runs with a guessed window: a failed read is the recorded client-safe error
            # outcome, its detail value-free (the exception class only) and the fault logged whole.
            logger.exception(
                "conversations: reading the reply window for route %r failed with %s",
                route.route_name,
                type(exc).__name__,
            )
            return _TargetTurn(
                _tool_error(f"reply window read failed ({type(exc).__name__})"), "none", pending, _route_target(route)
            )
        with _target_running(route, intake, person, locales):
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
                locales=locales,
                reply_window=window,
                unseen=unseen,
            )
            return _TargetTurn(outcome, action, pending, _route_target(route))
    finally:
        reset_conversation_turn(turn_token)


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
    succeeds (``None`` when the turn carries no owed greeting to burn). The caller threads that value
    through to the persist, so the greeting is burned only after the record durably lands.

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
    (:func:`_resolve_existing_person`) and carries the person fields into the tool payload exactly
    as a message turn would, but runs NONE of the person-WRITE path — no provisional mint, no
    greeting, no classify — because a structured event has no human sender to admit.
    """
    if intake.inbound_kind == "event":
        person = await _resolve_existing_person(intake.thread_id, multichannel)
        locales = await _turn_locales(route, intake, person)
        turn = await _target_outcome(route, intake, text, batch, locales, person, params, form, form_tag)
        return await _turn_record(intake, route, turn, person), None

    if multichannel is None:
        locales = await _turn_locales(route, intake, None)
        turn = await _target_outcome(
            route,
            intake,
            text,
            batch,
            locales,
            params=params,
            form=form,
            form_tag=form_tag,
            attachments=attachments,
            location=location,
        )
        return await _turn_record(intake, route, turn, None), None

    try:
        person, created = await cache.get_conversations_manager().persons.ensure_provisional(
            multichannel.target, multichannel.address_row(), locale=intake.inbound_locale
        )
    except PersonErasingError as exc:
        # The sender's person is being erased: the turn takes the error outcome with the refusal
        # as its detail. Sent again after the erase, the address starts a fresh person.
        logger.warning("conversations: turn on route %r refused: %s", route.route_name, exc)
        refused = _TargetTurn(_tool_error(error_text(exc)), "none", None, _route_target(route))
        return await _turn_record(intake, route, refused, None), None
    locales = await _turn_locales(route, intake, person)
    greeting_code = await pairing._mint_and_owe_greeting(multichannel, intake.thread_id, route) if created else None
    action = classify(text)
    if isinstance(action, Passthrough):
        turn = await _target_outcome(
            route, intake, text, batch, locales, person, params, form, form_tag, attachments, location
        )
    else:
        # ``greeting_code`` is the greeting's already-minted code, if any: a first-contact
        # ``/link`` reuses it rather than minting a SECOND code that rotation would delete,
        # leaving the greeting carrying a now-dead code (a Redeem/Unlink ignore it).
        outcome = await pairing._run_pairing_turn(multichannel, person, action, greeting_code, route, locales)
        turn = _TargetTurn(outcome, "none", None, _route_target(route))
    outcome, owed_greeting_thread_id = await pairing._deliver_with_owed_greeting(intake.thread_id, turn.outcome)
    return await _turn_record(intake, route, turn._replace(outcome=outcome), person), owed_greeting_thread_id


async def _turn_locales(route: ConversationRoute, intake: ConversationRecord, person: Person | None) -> tuple[str, ...]:
    """The languages of ``intake``'s conversation as they stand now."""
    return await conversation_locales(
        route, thread_id=intake.thread_id, person=person, inbound_locale=intake.inbound_locale
    )


async def _turn_record(
    intake: ConversationRecord, route: ConversationRoute, turn: _TargetTurn, person: Person | None
) -> ConversationRecord:
    """``intake`` completed with ``turn``: its outcome and the facts of the turn on ``route``.

    A failed turn's line is drawn in the conversation's languages as the turn left them.
    """
    locales = await _turn_locales(route, intake, person) if isinstance(turn.outcome, _FailedOutcome) else ()
    return _outcome_record(
        intake,
        turn.outcome,
        route,
        locales=locales,
        target_action=turn.target_action,
        target=turn.target,
        unseen_pending=turn.unseen_pending,
    )


async def _persist_completed(
    completed: ConversationRecord,
    message_id: str,
    *,
    route: ConversationRoute,
    owed_greeting_thread_id: str | None = None,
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

    The media the answer names are claimed for the record around the persist (:func:`write_answer`), as the principal
    the turn of ``route`` acts as; the record returned is the one written, an answer naming a media it cannot take
    being the turn's error outcome.

    ``owed_greeting_thread_id`` (set by :func:`_resolve_turn_record` when this record delivers a
    first-contact greeting) names the thread whose owed greeting is BURNED — but only after the
    guarded persist SUCCEEDED. A persist that lost the guard raises before the burn, so the greeting
    stays owed and rides the successor turn; a worker that dies between the persist and the burn
    leaves it owed too, so the next delivering turn re-delivers it once (the crash-window trade for
    never dropping it).
    """
    store = cache.get_conversations_manager().records

    async def persist(record: ConversationRecord) -> None:
        outcome = await store.complete_record(record)
        if outcome != 1:
            raise RuntimeError(
                f"conversations: record {message_id} is no longer at intake "
                f"(complete_record answered {outcome} for a {record.delivery_status.value!r} outcome); its outcome "
                "was resolved elsewhere and this turn's outcome is discarded"
            )

    # An owed greeting is the first part of the answer that carries it.
    greeting = tuple((completed.answer_parts or [])[:1]) if owed_greeting_thread_id is not None else ()
    completed = await write_answer(
        completed, route, persist, principal=route_turn_principal(route), leading_parts=greeting
    )
    await announce_failed_turn(completed)
    if owed_greeting_thread_id is not None:
        await store.burn_owed_greeting(owed_greeting_thread_id)
    return completed
