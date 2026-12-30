"""The conversation routes that name a connection: who answers for them before it goes, and who is told after.

A route names its connection by ``connection_id``. The referee answers, on the delete seam, every route
that names one of the connections asked; once an account's end has removed one, the owner of each
other route naming it gets one notice.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping

from tai42_contract.app import tai42_app
from tai42_contract.connectors.models import CONNECTION_KIND
from tai42_contract.conversations import ROUTE_KIND, ConversationRoute, door_channel
from tai42_contract.tools import ReferenceHolder
from tai42_kit.ownership.held_names import held_name_gone

from tai42_skeleton.access_control.write_audience import UnknownAudienceError, addressee_of
from tai42_skeleton.channels.notifications_sink import NotificationSubject, notification_id, record_notification
from tai42_skeleton.connectors.providers.registry import get_connector
from tai42_skeleton.conversations.route_writes import channel_connector_id
from tai42_skeleton.tools import holder_kinds


def routes_naming_connections(
    routes: Mapping[str, ConversationRoute], connection_ids: Collection[str]
) -> list[tuple[str, ConversationRoute]]:
    """``(connection id, route)`` per route of ``routes`` that names one of ``connection_ids``, in name order."""
    asked = frozenset(connection_ids)
    return [
        (route.connection_id, route)
        for _, route in sorted(routes.items())
        if route.connection_id is not None and route.connection_id in asked
    ]


async def _route_connection_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    from tai42_skeleton.operations.reference_graph import stored_routes

    routes, unreadable = await stored_routes()
    if unreadable:
        raise RuntimeError(f"{unreadable} stored conversation route(s) could not be read")
    holders: dict[str, list[ReferenceHolder]] = {}
    for connection_id, route in routes_naming_connections(routes, names):
        holder = holder_kinds.CONVERSATION_ROUTE.holder(
            name=route.route_name,
            summary=f"conversation route {route.route_name!r} answers from connection {connection_id}",
        )
        holders.setdefault(connection_id, []).append(holder)
    return holders


def register_route_connection_referee() -> None:
    """Arm the referee on the live app's delete seam, for connections; the collection is reset at each start."""
    tai42_app.tools.register_delete_referee(_route_connection_referee, CONNECTION_KIND.key)


async def tell_connection_gone(route: ConversationRoute, connection_id: str) -> None:
    """Notify ``route``'s owner that the connection it names is gone; told again, it reads as the one notice.

    An owner no principal row bears is the ended account itself, whose route goes or passes with it:
    nobody is told.
    """
    try:
        address = await addressee_of(route.owner)
    except UnknownAudienceError:
        return
    await record_notification(
        f"{held_name_gone(CONNECTION_KIND.noun.one, connection_id)}. "
        f"Name another {_account_noun(route)} on {route.route_name}, or delete it.",
        address=address,
        subject=NotificationSubject.record(ROUTE_KIND.key, route.route_name, owner=route.owner),
        notification_id=notification_id("route", route.route_name, connection_id),
    )


def _account_noun(route: ConversationRoute) -> str:
    """What the connector of ``route``'s channel calls one account, else a connection's own noun."""
    channel = door_channel(route.door)
    if channel is None or channel not in tai42_app.channels.names():
        return CONNECTION_KIND.noun.one
    connector_id = channel_connector_id(channel)
    try:
        return CONNECTION_KIND.noun.one if connector_id is None else get_connector(connector_id).descriptor.noun.one
    except KeyError:
        return CONNECTION_KIND.noun.one


__all__ = ["register_route_connection_referee", "routes_naming_connections", "tell_connection_gone"]
