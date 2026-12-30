"""The conversation the running work answers, and the identity a send it makes into that conversation goes from."""

from __future__ import annotations

from typing import NamedTuple

from tai42_contract.conversations import ConversationRoute, current_conversation_turn, door_channel
from tai42_contract.tools import get_run_delivery

from tai42_skeleton.channels.registry import resolve_channel
from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.address import canonical_address
from tai42_skeleton.conversations.turn_lead import turn_lead_record


class ConversationSender(NamedTuple):
    """The route a send into the run's conversation is made on, and the identity it goes from."""

    route_name: str
    sender_identity: str


async def conversation_sender_identity(channel: str, recipient: str | None) -> ConversationSender | None:
    """The route and identity a send on ``channel`` to ``recipient`` goes from when it is into the run's conversation.

    It is when ``channel`` is the one the running work answers on (:func:`answered_conversation`) and the
    address the channel gives ``recipient`` from that conversation's identity is the conversation's own, however
    the caller spelled it. Any other send — outside a conversation, on another channel, to another
    address — returns ``None``: the channel resolves its own default. A conversation whose route
    or record cannot be resolved raises, as the answer's delivery does, and so does the channel's refusal
    to resolve ``recipient``.
    """
    if recipient is None:
        return None
    answered = await answered_conversation()
    if answered is None:
        return None
    route, address = answered
    if door_channel(route.door) != channel or route.our_identity is None:
        return None
    resolved = await resolve_channel(channel).resolve_address(recipient, route.our_identity)
    if canonical_address(resolved.address) != canonical_address(address):
        return None
    return ConversationSender(route.route_name, route.our_identity)


async def answered_conversation() -> tuple[ConversationRoute, str] | None:
    """The route and participant address of the conversation the running work answers; ``None`` where it answers none.

    An act of a session answers the conversation its turn came through. An act inside a conversation turn
    answers the turn's lead message, its route and the address it came from, where the turn's reply
    goes; a turn whose lead record or route is gone raises. An act of a resumed run out of any turn
    answers where its late reply goes (:func:`resolve_completion_target`).
    """
    # Deferred: the turn package imports the channel layer, which the interactions and notify
    # modules calling this sit under.
    from tai42_skeleton.conversations.turn.completion_delivery import (
        DELIVER_TOOL_COMPLETION_NAME,
        resolve_completion_target,
    )
    from tai42_skeleton.interactions.session_ask import current_session_asker

    asker = current_session_asker()
    if asker is not None:
        answered = await asker.answered_conversation()
        return None if answered is None else (answered.route, answered.address)
    turn = current_conversation_turn()
    if turn is not None:
        manager = cache.get_conversations_manager()
        lead = await turn_lead_record(manager.records)
        if lead is None:
            raise RuntimeError(f"conversations: the record {turn.message_id!r} of the turn in flight is gone")
        route = await manager.get_route(lead.route_name)
        if route is None:
            raise RuntimeError(
                f"conversations: route {lead.route_name!r} of the turn's record {lead.message_id!r} no longer exists"
            )
        return route, lead.client_address
    bound = get_run_delivery()
    if bound is None or bound.tool != DELIVER_TOOL_COMPLETION_NAME:
        return None
    context = bound.context or {}
    delivery = await resolve_completion_target(context["route_name"], context["client_address"])
    return delivery.route, delivery.client_address
