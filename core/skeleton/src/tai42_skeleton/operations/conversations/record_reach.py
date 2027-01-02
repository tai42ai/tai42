"""Who reads a conversation route's records and a linked person, and how much of each.

A route's records are read by its readers through the one check and, on an api-door route, by
the principal a record's address names: in a route-keyed thread by the address the thread is
keyed to, in a linked person's thread, on that route's leg, by the addresses the person holds
on the route. The route's owner reads a record whole; every other reader reads the caller
projection. A linked person spans several routes: it is read by the readers of its routes, each
reading the addresses on the routes it reads.
"""

from __future__ import annotations

from collections.abc import Callable, Collection

from tai42_contract.access_control import acting_principal
from tai42_contract.conversations import ConversationRoute, Person, PersonAddress, conversation_door_kind
from tai42_contract.ownership import OwnershipAct, RecordDisabledError, RecordOutOfReachError

from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.person_thread import person_routes
from tai42_skeleton.conversations.turn.keys import _api_address_principal
from tai42_skeleton.ownership.check import acting_owns, check_act, records_in_reach


async def reads_route(route: ConversationRoute, addressed: Collection[str]) -> bool:
    """Whether the acting principal reads every record of ``route``, or only those addressed to it.

    ``True`` for a reader of the route through the one check; ``False`` where, on an api-door
    route, one of the ``addressed`` addresses names the acting principal. Anyone else meets the one
    check's refusal as it raised it. An empty ``addressed`` admits the route's readers alone.
    """
    try:
        await check_act(route, OwnershipAct.READ, name=route.route_name)
    except (RecordOutOfReachError, RecordDisabledError):
        if not any(_address_names_the_acting_principal(route, address) for address in addressed):
            raise
        return False
    return True


def addressed_to_the_acting_principal(route: ConversationRoute) -> Callable[[ConversationRecord], bool]:
    """The predicate that keeps the records of ``route`` whose address names the acting principal."""
    return lambda record: _address_names_the_acting_principal(route, record.client_address)


def _address_names_the_acting_principal(route: ConversationRoute, address: str) -> bool:
    """Whether ``route`` is an api-door route and ``address`` names the acting principal."""
    if conversation_door_kind(route.door) != "api":
        return False
    principal = acting_principal()
    return principal is not None and _api_address_principal(address) == principal


def record_view(record: ConversationRecord, route: ConversationRoute, *, delivers: bool = False) -> dict[str, object]:
    """``record`` as the acting principal reads it, ``route`` its route.

    The whole record where the acting principal owns the route, whose key the turn ran as; the
    caller projection otherwise. ``delivers`` says the read is the delivery to the principal the
    record's address names: that principal is given the answer as it is sent, a masked code in it
    included.
    """
    if delivers and _address_names_the_acting_principal(route, record.client_address):
        answer, parts = record.delivered_answer()
        record = record.model_copy(update={"answer": answer, "answer_parts": parts})
    return record.view() if acting_owns(route) else record.caller_view()


async def routes_in_reach(
    manager: BaseConversationsManager, route_names: Collection[str]
) -> dict[str, ConversationRoute]:
    """The routes ``route_names`` name that the acting principal reads, by name, in name order."""
    stored = [(name, await manager.get_route(name)) for name in sorted(route_names)]
    return dict(await records_in_reach(((name, route) for name, route in stored if route is not None)))


def addresses_on(person: Person, reached: Collection[str]) -> list[PersonAddress]:
    """``person``'s addresses, in the order it holds them, each cut to the ``reached`` routes and dropped with none."""
    return [
        address.model_copy(update={"routes": [name for name in address.routes if name in reached]})
        for address in person.addresses
        if any(name in reached for name in address.routes)
    ]


async def person_in_reach(manager: BaseConversationsManager, person: Person) -> Person | None:
    """``person`` as the acting principal reads it, or ``None`` where it reads none of its routes."""
    addresses = addresses_on(person, await routes_in_reach(manager, person_routes(person)))
    return person.model_copy(update={"addresses": addresses}) if addresses else None
