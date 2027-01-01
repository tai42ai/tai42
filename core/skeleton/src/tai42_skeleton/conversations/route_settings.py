"""A conversation route's settings: its own values over the installation's, read by route, by name and by thread."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from tai42_kit.settings import own_model_of, own_over

from tai42_skeleton.conversations.person_thread import person_routes
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.thread_ids import RouteThreadId, parse_thread_id

if TYPE_CHECKING:
    from tai42_contract.conversations import ConversationRoute

    from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager

logger = logging.getLogger(__name__)


class RouteOwnSettings(
    own_model_of(
        ConversationsSettings,
        (
            "answer_retention_ttl_seconds",
            "sync_wait_max_seconds",
            "working_signal_max_seconds",
            "max_outbound_chunks",
            "pair_code_ttl_seconds",
            "owed_greeting_ttl_seconds",
        ),
    )
):
    """The settings a conversation route may set its own value of, each a member of the route row by its name."""


def route_settings(route: ConversationRoute | None, settings: ConversationsSettings) -> ConversationsSettings:
    """``settings`` with the values ``route`` sets laid over them; ``settings`` themselves where there is no route."""
    if route is None:
        return settings
    own = {name: getattr(route, name) for name in RouteOwnSettings.model_fields}
    return own_over(settings, RouteOwnSettings.model_validate(own))


async def _readable_route(manager: BaseConversationsManager, route_name: str) -> ConversationRoute | None:
    """The standing route ``route_name``; ``None`` where it is gone, or, logged, where its row does not parse."""
    try:
        return await manager.get_route(route_name)
    except ValueError:
        logger.warning(
            "conversations: the row of route %r does not parse; the installation's settings stand for its own",
            route_name,
            exc_info=True,
        )
        return None


async def named_route_settings(
    manager: BaseConversationsManager, route_name: str, settings: ConversationsSettings
) -> ConversationsSettings:
    """:func:`route_settings` of the route ``route_name``; ``settings`` themselves where it is gone or unreadable."""
    return route_settings(await _readable_route(manager, route_name), settings)


async def thread_retention_ttl_seconds(
    manager: BaseConversationsManager, thread_id: str, settings: ConversationsSettings
) -> int:
    """How long the keys held for the whole thread ``thread_id``, its mode and its stated language, are kept.

    A route-keyed thread takes its route's answer retention. A linked person's thread takes the longest among the
    standing routes the person spans, a person a link absorbed spanning its survivor's. The installation's where
    no such route or person stands. Raises :class:`ThreadIdError` for an id outside the thread grammar.
    """
    thread = parse_thread_id(thread_id)
    if isinstance(thread, RouteThreadId):
        return (await named_route_settings(manager, thread.route_name, settings)).answer_retention_ttl_seconds
    person = await manager.persons.get_by_id_or_survivor(thread.person_id)
    spanned = [] if person is None else [await _readable_route(manager, name) for name in person_routes(person)]
    return max(
        (route_settings(route, settings).answer_retention_ttl_seconds for route in spanned if route is not None),
        default=settings.answer_retention_ttl_seconds,
    )


__all__ = [
    "RouteOwnSettings",
    "named_route_settings",
    "route_settings",
    "thread_retention_ttl_seconds",
]
