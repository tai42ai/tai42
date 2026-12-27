"""Reads over a LINKED person's aggregated thread: the routes it spans, its newest record and where it answers."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.thread_ids import address_thread_id, person_id_of

if TYPE_CHECKING:
    from tai42_contract.conversations import Person

    from tai42_skeleton.conversations.models import ConversationRecord
    from tai42_skeleton.conversations.records import ConversationRecordStore


def person_routes(person: Person) -> set[str]:
    """Every route name the person has written under, straight off its address rows.

    The routes whose indexes the aggregated transcript spans and the authz checks read.
    """
    return {route for address in person.addresses for route in address.routes}


def _held_addresses(person: Person) -> set[tuple[str, str]]:
    """Every ``(route name, address)`` the person writes from now, straight off its address rows."""
    return {(route, address.address) for address in person.addresses for route in address.routes}


async def _newest_from_the_person(
    store: ConversationRecordStore, person: Person, route_names: Sequence[str], thread_id: str
) -> ConversationRecord | None:
    """The newest record of ``thread_id`` across ``route_names`` that ``person`` wrote from an address they hold now.

    A send record (``origin`` ``"send"``) marks where the deployment sent to, and a record from an address an unlink
    has detached since is no longer where the person writes from: both are skipped. The merged index is read newest
    first through :meth:`ConversationRecordStore.iter_thread_records`. ``None`` when none is left; each caller raises
    its own error on ``None``.
    """
    held = _held_addresses(person)
    async for record in store.iter_thread_records(route_names, thread_id):
        if record.origin != "send" and (record.route_name, record.client_address) in held:
            return record
    return None


async def newest_person_thread_record(
    store: ConversationRecordStore, person: Person, thread_id: str
) -> ConversationRecord | None:
    """The newest record of ``person``'s aggregated thread ``thread_id`` they wrote from an address they hold now."""
    return await _newest_from_the_person(store, person, sorted(person_routes(person)), thread_id)


async def newest_person_route_record(
    store: ConversationRecordStore, person: Person, route_name: str, thread_id: str
) -> ConversationRecord | None:
    """The newest record on ``route_name`` of ``person``'s thread ``thread_id`` from an address they hold now."""
    return await _newest_from_the_person(store, person, [route_name], thread_id)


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
