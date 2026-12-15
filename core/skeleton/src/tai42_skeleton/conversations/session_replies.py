"""A session's replies to an address of a conversation route, each sent through the route's answer delivery.

A reply is a text of the session's — a turn's ``message.final`` — or a line of the route's catalogue the session owes
the address — ``unavailable`` for an input it dropped, ``error`` for an input whose turn ended with no reply. It is
minted as an ``operator`` record of the address's conversation, keyed by what it answers — a text names the session
as its target, so the thread reads it as the session's own, and a text of a turn on a route's message names that
message's record as its turn, so the message's held state writes settle on it — and driven through the delivery
machine before the call returns: a send made again for the same key finds the record and drives the delivery
it began, so the address reads a reply twice only where the medium accepted it twice. A route that no longer exists
carries no reply: the reply is logged at ERROR and nothing is sent.
"""

from __future__ import annotations

import logging

from tai42_skeleton.access_control.user import PLATFORM_PROVENANCE_PREFIX
from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.delivery import deliver
from tai42_skeleton.conversations.turn.outcome import _ResolvedOutcome, _text_part, owed_line_text
from tai42_skeleton.conversations.turn.record import _new_record, _outcome_fields
from tai42_skeleton.conversations.turn.routing import _multichannel_context, _resolve_thread_id
from tai42_skeleton.sessions.address_reply import SessionReply

logger = logging.getLogger(__name__)

#: The sending principal of a session's reply: no person sent it.
SESSION_REPLY_PRINCIPAL = f"{PLATFORM_PROVENANCE_PREFIX}session-reply"


async def send_session_reply(reply: SessionReply) -> None:
    """Mint ``reply``'s record where it is not yet, then drive its delivery; a gone route sends nothing, logged."""
    manager = cache.get_conversations_manager()
    route = await manager.get_route(reply.route_name)
    if route is None:
        logger.error(
            "conversations: session reply %s goes to route %r, which no longer exists; nothing is sent",
            reply.reply_id,
            reply.route_name,
        )
        return
    if await manager.records.get_record(reply.reply_id) is None:
        text = reply.text if reply.text is not None else owed_line_text(route, reply.line or "error")
        multichannel = await _multichannel_context(route, address=reply.address, accountable=reply.address)
        record = _new_record(
            route=route,
            message_id=reply.reply_id,
            thread_id=await _resolve_thread_id(route, multichannel, reply.address),
            client_address=reply.address,
            caller_principal=SESSION_REPLY_PRINCIPAL,
            provider_message_id=None,
            inbound_text="",
            origin="operator",
            engine_originated=reply.engine_originated,
            turn_message_id=reply.turn_message_id,
            **_outcome_fields(
                route.door,
                _ResolvedOutcome(parts=[_text_part(text)]),
                route,
                inbound_kind="message",
                target_action=None,
                target=None if reply.session_id is None else ("session", reply.session_id),
                unseen_pending=None,
            ),
        )
        await manager.records.create_record(record, route=route, refresh_mode=True)
    await deliver(reply.reply_id)


__all__ = ["SESSION_REPLY_PRINCIPAL", "send_session_reply"]
