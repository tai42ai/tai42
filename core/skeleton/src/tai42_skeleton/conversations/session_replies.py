"""A session's replies to an address of a conversation route, each sent through the route's answer delivery.

A reply is a text of the session's — a turn's ``message.final`` — or a line of the route's catalogue the session owes
the address — ``unavailable`` for an input it dropped, ``error`` for an input whose turn failed or ran and ended with no
reply — sent as a failed turn's line is. It is
minted as an ``operator`` record of the address's conversation, keyed by what it answers — a text names the session
as its target, so the thread reads it as the session's own, and a text of a turn on a route's message names that
message's record as its turn, so the message's held state writes settle on it — and driven through the delivery
machine before the call returns: a send made again for the same key finds the record and drives the delivery
it began, so the address reads a reply twice only where the medium accepted it twice; a record forgotten with its thread
between its mint and its send is minted again, in the thread the address goes by then. A route with a reply program
builds a text's parts from ``{text, structured?}`` as it builds them from a tool's result, under a ``$turn`` rebuilt
from the route's record of the message with the session's read, as of the reply, of the thread it is delivered on: its
null makes the reply silence, a record that names no turn, and its failure the reply's failed record, the sender
reading the route's error line. A turn no participant sent — a structured event's, whose reply carries the event's
kind, or one the session's engine opened — is answered by no catalogue line: none is owed it, its reply's failure
sends none and is logged at ERROR, and a part the channel refuses earns no notice. A linked person's key goes where
the person last wrote from on the route. A route that no longer exists carries no reply: the reply is logged at ERROR
and nothing is sent.
"""

from __future__ import annotations

import logging
from typing import Literal

from tai42_contract.conversations import ConversationRoute

from tai42_skeleton.access_control.deployment import PLATFORM_PROVENANCE_PREFIX
from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.delivery import deliver
from tai42_skeleton.conversations.language import conversation_locales
from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.person_thread import key_address
from tai42_skeleton.conversations.turn.answer_media import write_answer
from tai42_skeleton.conversations.turn.failed_turn import log_failure_without_line
from tai42_skeleton.conversations.turn.outcome import (
    _FailedOutcome,
    _ResolvedOutcome,
    _SilentOutcome,
    _text_part,
)
from tai42_skeleton.conversations.turn.record import _new_record, _outcome_fields
from tai42_skeleton.conversations.turn.route_identity import route_turn_principal
from tai42_skeleton.conversations.turn.route_reply import mapped_reply, rebuild_late_reply_turn
from tai42_skeleton.conversations.turn.routing import _multichannel_context, _resolve_thread
from tai42_skeleton.conversations.turn.unseen import read_session_unseen
from tai42_skeleton.conversations.turn_sender import participant_sent_turn
from tai42_skeleton.sessions.address_reply import SessionReply
from tai42_skeleton.sessions.queue import queued_input_messages

logger = logging.getLogger(__name__)

#: The sending principal of a session's reply: no person sent it.
SESSION_REPLY_PRINCIPAL = f"{PLATFORM_PROVENANCE_PREFIX}session-reply"

#: What failed of the input each catalogue line answers, as the line's record keeps it.
_LINE_FAILURES: dict[Literal["unavailable", "error"], str] = {
    "unavailable": "the session dropped the input",
    "error": "the session's turn on the input ended with no text",
}


async def send_session_reply(reply: SessionReply) -> None:
    """Mint ``reply``'s record where it is not yet, then drive its delivery.

    A gone route, and a key whose address the route no longer holds, send nothing, logged at ERROR; a catalogue line
    on a turn no participant sent sends nothing, logged. A record forgotten with its thread before its send is minted
    again, in the thread the address goes by then.
    """
    manager = cache.get_conversations_manager()
    route = await manager.get_route(reply.route_name)
    if route is None:
        logger.error(
            "conversations: session reply %s goes to route %r, which no longer exists; nothing is sent",
            reply.reply_id,
            reply.route_name,
        )
        return
    while True:
        if await manager.records.get_record(reply.reply_id) is None and not await _mint_reply_record(
            manager, route, reply
        ):
            return
        if await deliver(reply.reply_id):
            return
        logger.info(
            "conversations: session reply %s was forgotten with its thread before its send; it is minted again in "
            "the thread %r goes by now",
            reply.reply_id,
            reply.address,
        )


async def _mint_reply_record(manager: BaseConversationsManager, route: ConversationRoute, reply: SessionReply) -> bool:
    """Create ``reply``'s record; ``False`` where the send ends with nothing sent, logged.

    The media the reply names are claimed for the record as the principal a turn of ``route`` acts as.
    """
    answered = None if reply.turn_message_id is None else await manager.records.get_record(reply.turn_message_id)
    participant_sent = participant_sent_turn(inbound_kind=reply.inbound_kind, engine_originated=reply.engine_originated)
    if reply.text is None and not participant_sent:
        logger.info(
            "conversations: session reply %s is the %r line of a turn on route %r no participant sent (its record: "
            "%s), so nothing is sent",
            reply.reply_id,
            reply.line,
            reply.route_name,
            reply.turn_message_id,
        )
        return False
    address = await key_address(manager.records, manager.persons, route.route_name, reply.address)
    if address is None:
        logger.error(
            "conversations: session reply %s goes to %r on route %r, which holds no address of it; nothing is sent",
            reply.reply_id,
            reply.address,
            reply.route_name,
        )
        return False
    multichannel = await _multichannel_context(route, address=address, accountable=address)
    thread = await _resolve_thread(route, multichannel, address)
    inbound_locale = answered.inbound_locale if answered is not None else None
    locales = await conversation_locales(
        route, thread_id=thread.thread_id, person=thread.person, inbound_locale=inbound_locale
    )
    outcome = await _reply_outcome(route, reply, answered, address, thread.thread_id, locales)
    record = _new_record(
        route=route,
        message_id=reply.reply_id,
        thread_id=thread.thread_id,
        client_address=address,
        caller_principal=SESSION_REPLY_PRINCIPAL,
        provider_message_id=None,
        inbound_text="",
        inbound_kind=reply.inbound_kind,
        inbound_locale=inbound_locale,
        origin="operator",
        engine_originated=reply.engine_originated,
        multichannel=multichannel is not None,
        turn_message_id=None if isinstance(outcome, _SilentOutcome) or reply.text is None else reply.turn_message_id,
        **_outcome_fields(
            route.door,
            outcome,
            route,
            participant_sent=participant_sent,
            locales=locales,
            target_action=None,
            target=None if reply.session_id is None else ("session", reply.session_id),
            unseen_pending=None,
            multichannel=multichannel is not None,
        ),
    )

    async def create(minted: ConversationRecord) -> None:
        await manager.records.create_record(minted, route=route, refresh_mode=True)

    written = await write_answer(record, route, create, principal=route_turn_principal(route))
    log_failure_without_line(written, failed=f"session reply {reply.reply_id}")
    return True


async def _reply_outcome(
    route: ConversationRoute,
    reply: SessionReply,
    answered: ConversationRecord | None,
    address: str,
    thread_id: str,
    locales: tuple[str, ...],
) -> _ResolvedOutcome | _SilentOutcome | _FailedOutcome:
    """What ``reply`` sends: its text, through the route's reply program where it has one, or its catalogue line.

    A catalogue line is a failed turn's. ``answered`` is the route's record of the message it answers,
    ``address`` where it goes, ``thread_id`` the thread it is delivered on and ``locales`` the
    conversation's languages.
    """
    session_id = reply.session_id
    if reply.text is None or session_id is None:
        line = reply.line or "error"
        return _FailedOutcome(error=_LINE_FAILURES[line], reply=None, owed=line)
    if route.reply_expr is None:
        return _ResolvedOutcome(parts=[_text_part(reply.text)])
    value: dict[str, object] = {"text": reply.text}
    if reply.structured is not None:
        value["structured"] = reply.structured
    turn = None
    if answered is not None:
        unseen = await read_session_unseen(
            route.route_name,
            thread_id,
            session_id=session_id,
            own=answered,
            skip=frozenset(),
            read_queued=lambda: queued_input_messages(session_id),
        )
        turn = await rebuild_late_reply_turn(
            answered,
            route,
            thread_id=thread_id,
            unseen=unseen,
            delivery_route=route,
            client_address=address,
            locales=locales,
        )
    return await mapped_reply(route, value, turn=turn, asks=[], parked=[])


__all__ = ["SESSION_REPLY_PRINCIPAL", "send_session_reply"]
