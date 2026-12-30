"""A person's threads: which they write in, which routes one is listed on, its newest record and where it answers."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, NamedTuple

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.thread_ids import address_thread_id, person_id_of, person_thread_id, route_thread_id

if TYPE_CHECKING:
    from tai42_contract.conversations import Person

    from tai42_skeleton.conversations.models import ConversationRecord
    from tai42_skeleton.conversations.persons import ConversationPersonStore
    from tai42_skeleton.conversations.records import ConversationRecordStore


def person_routes(person: Person) -> set[str]:
    """Every route name the person has written under, straight off its address rows.

    The routes whose indexes the aggregated transcript spans and the authz checks read.
    """
    return {route for address in person.addresses for route in address.routes}


def written_threads(person: Person) -> list[str]:
    """The threads ``person`` writes in now, each once.

    Their own thread while they hold two addresses or more; else their one address's route-keyed thread on
    each route it holds.
    """
    if len(person.addresses) > 1:
        return [person_thread_id(person.person_id)]
    [address] = person.addresses
    return [route_thread_id(route, address.address) for route in address.routes]


class ListedPerson(NamedTuple):
    """Who a person thread's id stands for now, and every route the thread is listed on."""

    person: Person
    routes: frozenset[str]


async def listed_person(persons: ConversationPersonStore, person_id: str) -> ListedPerson | None:
    """The person whose thread ``person_id`` names, with the routes that thread is listed on.

    The person is the row the id names, or the survivor of the link that absorbed it. The routes are the person's
    addresses' and those the named thread's writes recorded, which also name a route an unlink took off the
    person. ``None`` for an id with neither row nor survivor, and for a person being erased.
    """
    person = await persons.get_by_id_or_survivor(person_id)
    if person is None:
        return None
    return ListedPerson(person, frozenset(person_routes(person) | await persons.thread_routes(person_id)))


def _held_addresses(person: Person) -> set[tuple[str, str]]:
    """Every ``(route name, address)`` the person writes from now, straight off its address rows."""
    return {(route, address.address) for address in person.addresses for route in address.routes}


async def _newest_from_the_person(
    store: ConversationRecordStore, person: Person, route_names: Sequence[str], thread_ids: Sequence[str]
) -> ConversationRecord | None:
    """The newest record across ``route_names`` that ``person`` wrote from an address they hold now.

    It is of the first of ``thread_ids`` that holds one.
    A send record (``origin`` ``"send"``) marks where the deployment sent to, and a record from an address an unlink
    has detached since is no longer where the person writes from: both are skipped. The merged index is read newest
    first through :meth:`ConversationRecordStore.iter_thread_records`. ``None`` when none is left; each caller raises
    its own error on ``None``.
    """
    held = _held_addresses(person)
    for thread_id in dict.fromkeys(thread_ids):
        async for record in store.iter_thread_records(route_names, thread_id):
            if record.origin != "send" and (record.route_name, record.client_address) in held:
                return record
    return None


async def newest_person_thread_record(
    store: ConversationRecordStore, person: Person, *thread_ids: str
) -> ConversationRecord | None:
    """The newest record ``person`` wrote from an address they hold now, of the first of ``thread_ids`` holding one."""
    return await _newest_from_the_person(store, person, sorted(person_routes(person)), thread_ids)


async def newest_person_route_record(
    store: ConversationRecordStore, person: Person, route_name: str, *thread_ids: str
) -> ConversationRecord | None:
    """:func:`newest_person_thread_record` on ``route_name`` alone."""
    return await _newest_from_the_person(store, person, [route_name], thread_ids)


async def key_address(store: ConversationRecordStore, route_name: str, key: str) -> str | None:
    """The address a route's address key answers at: the address it is, or where a linked person last wrote from on it.

    A linked person's key names the person's thread; its newest record on the route from an address the person holds
    now, the survivor where a link absorbed them, gives the address, as an event addressed to that thread answers
    there. ``None`` where the route holds no such record; a key naming nobody raises :class:`LookupError`.
    """
    thread_id = address_thread_id(route_name, key)
    person_id = person_id_of(thread_id)
    if person_id is None:
        return key
    person = await cache.get_conversations_manager().persons.get_by_id_or_survivor(person_id)
    if person is None:
        raise LookupError(f"conversations: thread {thread_id!r} names person {person_id!r}, which does not exist")
    newest = await newest_person_route_record(store, person, route_name, thread_id)
    return None if newest is None else newest.client_address
