"""The languages of a conversation read outside a turn, from what stands of it: its thread, person and route."""

from __future__ import annotations

import logging

from tai42_contract.conversations import ConversationRoute

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.language import conversation_locales
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.turn.routing import (
    _multichannel_context,
    _resolve_existing_person,
    _resolve_thread,
)

logger = logging.getLogger("tai42_skeleton.conversations.turn")


async def standing_locales(
    route: ConversationRoute | None, *, thread_id: str, client_address: str, inbound_locale: str | None
) -> tuple[str, ...]:
    """The languages to try for the conversation of ``client_address`` on ``thread_id``, its person read READ-ONLY."""
    multichannel = (
        None
        if route is None
        else await _multichannel_context(route, address=client_address, accountable=client_address)
    )
    person = await _resolve_existing_person(thread_id, multichannel)
    return await conversation_locales(route, thread_id=thread_id, person=person, inbound_locale=inbound_locale)


async def address_locales(route: ConversationRoute, address: str, *, inbound_locale: str | None) -> tuple[str, ...]:
    """The languages to try for the conversation the canonical ``address`` has on ``route`` as it stands now."""
    multichannel = await _multichannel_context(route, address=address, accountable=address)
    thread = await _resolve_thread(route, multichannel, address)
    return await conversation_locales(
        route, thread_id=thread.thread_id, person=thread.person, inbound_locale=inbound_locale
    )


async def record_locales(route: ConversationRoute | None, record: ConversationRecord) -> tuple[str, ...]:
    """The languages to try for the conversation ``record`` belongs to."""
    return await standing_locales(
        route,
        thread_id=record.thread_id,
        client_address=record.client_address,
        inbound_locale=record.inbound_locale,
    )


async def line_wording(record: ConversationRecord) -> tuple[ConversationRoute | None, tuple[str, ...]]:
    """What words the platform's line on ``record``: its route as it stands and its conversation's languages.

    Neither is needed to send the line, so a read that fails is logged and answers ``(None, ())``, which
    words the line with the built-in text.
    """
    try:
        route = await cache.get_conversations_manager().get_route(record.route_name)
        return route, await record_locales(route, record)
    except Exception:
        logger.error(
            "conversations: could not read route %r and its conversation's languages for the line on record %s; "
            "the line takes the built-in text",
            record.route_name,
            record.message_id,
            exc_info=True,
        )
        return None, ()


__all__ = ["address_locales", "line_wording", "record_locales", "standing_locales"]
