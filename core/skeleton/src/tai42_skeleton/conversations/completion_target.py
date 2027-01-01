"""Where the late reply of a run is delivered: the tool that delivers it, and the route and address it goes to now."""

from __future__ import annotations

from typing import NamedTuple

from tai42_contract.conversations import ConversationRoute

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.person_thread import newest_person_thread_record
from tai42_skeleton.conversations.thread_ids import person_id_of
from tai42_skeleton.conversations.turn.errors import CompletionDeliveryError
from tai42_skeleton.conversations.turn.routing import _multichannel_context, _resolve_thread

# The registered name of the hidden GENERIC tool-route completion-delivery tool. The
# conversation door binds it (``set_park_completion``) around a TOOL turn, carrying the
# originating route name, the participant's address on it, the message id and inbound
# kind, so ANY parking
# tool may async-park with a path back to this participant; the parked tool's own resumer fires it
# with the deferred outcome and it maps that through the originating route's ``reply_expr`` +
# spawns delivery. Must equal the registered tool name. Knows nothing of the parking tool —
# only the route contract.
DELIVER_TOOL_COMPLETION_NAME = "deliver_tool_completion"


class CompletionTarget(NamedTuple):
    """Where a resumed answer is delivered: the route and the participant address it goes to."""

    route: ConversationRoute
    client_address: str


async def resolve_completion_target(route_name: str, client_address: str) -> CompletionTarget:
    """Where the late reply of a run that answers ``client_address`` on ``route_name`` goes now.

    A linked person is one participant on all their channels, so the reply goes to where they LAST wrote from on
    their thread: the route and client_address of its newest record that is not a send record, from an address they
    hold now. Everyone else, and a linked person whose thread holds no such record, is answered at
    ``client_address`` itself. A route that is gone raises :class:`CompletionDeliveryError`.
    """
    manager = cache.get_conversations_manager()
    route = await _live_route(route_name)
    multichannel = await _multichannel_context(route, address=client_address, accountable=client_address)
    thread = await _resolve_thread(route, multichannel, client_address)
    if thread.person is None or person_id_of(thread.thread_id) is None:
        return CompletionTarget(route, client_address)
    newest = await newest_person_thread_record(manager.records, thread.person, thread.thread_id)
    if newest is None:
        return CompletionTarget(route, client_address)
    return CompletionTarget(await _live_route(newest.route_name), newest.client_address)


async def _live_route(route_name: str) -> ConversationRoute:
    """The route ``route_name``; :class:`CompletionDeliveryError` where it is gone."""
    route = await cache.get_conversations_manager().get_route(route_name)
    if route is None:
        raise CompletionDeliveryError(f"route {route_name!r} of a parked run's reply no longer exists")
    return route
