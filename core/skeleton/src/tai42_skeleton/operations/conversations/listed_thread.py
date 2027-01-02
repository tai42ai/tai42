"""The thread a caller names on a route: its id read against the route, and the conversation it stands for now."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.conversations import ConversationRoute

from tai42_skeleton.conversations.thread_ids import (
    PersonThreadId,
    RouteThreadId,
    ThreadIdError,
    parse_thread_id,
    route_thread_id,
)
from tai42_skeleton.operations.errors import BadRequestError

from .backend import _thread_not_found

if TYPE_CHECKING:
    from tai42_skeleton.conversations.turn.routing import _Thread


def _thread_named(thread_id: str, route_name: str) -> RouteThreadId | PersonThreadId:
    """The thread ``thread_id`` names, a route-keyed one being ``route_name``'s own.

    A route-keyed id must carry the route's ``bridge:{route_name}:`` prefix — a route slug carries no ``:``, so the
    prefix is unambiguous. The check is the sole guard keeping an act on one route from another route's thread; a
    mismatch, and an id outside the grammar, is a 400.
    """
    prefix = route_thread_id(route_name, "")
    if thread_id.startswith(prefix) and not thread_id[len(prefix) :].strip():
        raise BadRequestError(f"thread_id {thread_id!r} carries no address after its route prefix")
    refusal = BadRequestError(
        f"thread_id {thread_id!r} is not a thread of route {route_name!r}: it must start with {prefix!r}"
    )
    try:
        parsed = parse_thread_id(thread_id)
    except ThreadIdError as exc:
        raise refusal from exc
    if isinstance(parsed, RouteThreadId) and parsed.route_name != route_name:
        raise refusal
    return parsed


async def _conversation_of(route: ConversationRoute, thread_id: str) -> _Thread:
    """The conversation ``thread_id`` stands for now on ``route``.

    An id that is no thread of the route is a 400; a person's thread off the route, or whose conversation is on
    another route, is a 404.
    """
    from tai42_skeleton.conversations.turn.routing import resolve_listed_thread

    conversation = await resolve_listed_thread(route, _thread_named(thread_id, route.route_name))
    if conversation is None:
        raise _thread_not_found(thread_id)
    return conversation
