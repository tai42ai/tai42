"""The mode in force for a conversation thread: its own override, or the default of the route it is on.

The override is read from the store of :mod:`~tai42_skeleton.conversations.mode_store`; where none is set,
:func:`default_mode` answers.
"""

from __future__ import annotations

from typing import Literal

from tai42_contract.conversations import ConversationMode, ConversationRoute

from tai42_skeleton.conversations.person_thread import person_routes
from tai42_skeleton.conversations.thread_ids import person_id_of

#: Where a thread's mode comes from: its own override (``thread``) or its route's default (``route``).
ModeSource = Literal["thread", "route"]


async def effective_mode(route: ConversationRoute, thread_id: str) -> ConversationMode:
    """The mode in force for ``thread_id`` on ``route``.

    The per-thread override if set, else the no-override default from
    :func:`default_mode`.
    """
    from tai42_skeleton.conversations.cache import get_conversations_manager

    override = await get_conversations_manager().modes.get_mode(thread_id)
    return override if override is not None else await default_mode(route, thread_id)


async def default_mode(route: ConversationRoute, thread_id: str) -> ConversationMode:
    """The no-override default for ``thread_id``.

    A route-keyed thread takes its route's ``initial_mode``. A LINKED person's aggregated
    thread (``bridge:@person:`` prefix) spans several routes and one operator control
    decision covers them all: it defaults to ``manual`` when ANY route the person's
    addresses span defaults to ``manual``, so a linked person is never silently
    agent-served on a channel an operator meant to hold by hand, else ``agent``. A person
    a link absorbed folds its survivor's routes, and a route that is gone imposes nothing. A
    person row that has vanished, or whose erase has begun, falls back to the named route's
    default.
    """
    person_id = person_id_of(thread_id)
    if person_id is None:
        return route.initial_mode
    from tai42_skeleton.conversations.cache import get_conversations_manager

    manager = get_conversations_manager()
    person = await manager.persons.get_by_id_or_survivor(person_id)
    if person is None:
        return route.initial_mode
    for name in person_routes(person):
        spanned = await manager.get_route(name)
        if spanned is not None and spanned.initial_mode == "manual":
            return "manual"
    return "agent"


__all__ = [
    "default_mode",
    "effective_mode",
]
