"""Resolve a route, its multichannel context and the thread key for an inbound.

The per-accept multichannel context decides the thread key and, later, the pairing turn
and greeting; the channel-door route lookup matches ``(channel, our_identity)`` by exact
canonical equality.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from tai42_contract.conversations import ConversationDoor, ConversationRoute, Person, PersonAddress

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.address import answers_for
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.pair_codes import MintingConversation
from tai42_skeleton.conversations.person_thread import listed_person, written_threads
from tai42_skeleton.conversations.persons import PairingTarget
from tai42_skeleton.conversations.thread_ids import (
    PersonThreadId,
    RouteThreadId,
    person_id_of,
    person_thread_id,
    route_thread_id,
)
from tai42_skeleton.conversations.turn.errors import ConversationRouteResolutionError
from tai42_skeleton.conversations.turn.keys import _throttle_source_key


@dataclass(frozen=True)
class _Multichannel:
    """The per-accept multichannel context for a target with ``multichannel: true``.

    Carries the target, the sending address in the door's own terms, the accountable
    party the redeem throttle keys on, and the first-contact greeting template. ``None``
    everywhere multichannel is OFF, which leaves an unconfigured or unlinked
    conversation unchanged.

    ``address`` is the PERSON IDENTITY (the thread, the transcript, the pair-code's
    stored conversation); ``accountable`` is the rotation-resistant party the
    brute-force throttle scopes to — the api ``caller_principal`` or the channel
    ``cap_key`` — and is NEVER the conversation address.
    """

    target: PairingTarget
    door: ConversationDoor
    our_identity: str | None
    address: str
    accountable: str
    route_name: str
    greeting_template: str | None

    def address_row(self) -> PersonAddress:
        """This sending address as a fresh :class:`PersonAddress` row (its route attributed)."""
        return PersonAddress(
            door=self.door,
            routes=[self.route_name],
            our_identity=self.our_identity,
            address=self.address,
            linked_at=datetime.now(UTC),
        )

    def minting_conversation(self) -> MintingConversation:
        """This conversation as the value a minted pair code stores.

        The redeem side rebuilds a complete address from it.
        """
        return MintingConversation(
            target_kind=self.target.target_kind,
            target_name=self.target.target_name,
            route_name=self.route_name,
            door=self.door,
            our_identity=self.our_identity,
            address=self.address,
        )

    def throttle_source_key(self) -> str:
        """The redeem-throttle source key for this accept.

        This accept's DOOR-QUALIFIED accountable party (the api ``caller_principal`` or
        the channel ``cap_key``), NOT the conversation address — so an attacker cannot
        rotate a caller-composed address to dodge the lock.
        """
        return _throttle_source_key(self.door, self.accountable)


async def _multichannel_context(route: ConversationRoute, *, address: str, accountable: str) -> _Multichannel | None:
    """The multichannel context for ``route``, or ``None`` when multichannel is off.

    ``None`` when the target has no config row or its ``multichannel`` is off
    (default-false). Read once per accept, BEFORE the gates: it decides the thread key
    and, later, the pairing turn and greeting.

    The sending address is on ``route``'s door and identity. ``address`` is the conversation
    identity; ``accountable`` is the rotation-resistant
    party the redeem throttle scopes to (the caller of the door, the same key its rate
    cap uses).
    """
    config = await cache.get_conversations_manager().target_configs.get(route.target_kind, route.target_name)
    if config is None or not config.multichannel:
        return None
    return _Multichannel(
        target=PairingTarget(target_kind=route.target_kind, target_name=route.target_name),
        door=route.door,
        our_identity=route.our_identity,
        address=address,
        accountable=accountable,
        route_name=route.route_name,
        greeting_template=config.greeting_template,
    )


@dataclass(frozen=True, slots=True)
class _Thread:
    """The thread an address's conversation goes by, and the person of the address.

    ``person`` is ``None`` off a multichannel target and for an address with no person yet.
    """

    thread_id: str
    person: Person | None


async def _masks_reply(record: ConversationRecord) -> bool:
    """Whether a pairing code in a reply to ``record``'s ask is masked: its route's target has multichannel on.

    A route deleted since names no target, and the record's own statement of it holds.
    """
    route = await cache.get_conversations_manager().get_route(record.route_name)
    if route is None:
        return record.multichannel
    address = record.client_address
    return await _multichannel_context(route, address=address, accountable=address) is not None


async def _resolve_thread(route: ConversationRoute, multichannel: _Multichannel | None, address: str) -> _Thread:
    """The thread key for this accept, with the person its read found.

    A LINKED person on any multichannel target keys the aggregated
    ``bridge:@person:{person_id}`` thread; everyone else uses the route-keyed
    ``bridge:{route}:{address}``. Read-only: no person row is created here, so a
    redelivered, refused or shed message never mints identity.

    In-flight merge race: a turn admitted under the old key while the merge lands
    completes under that key (its FIFO slot lives there); the NEXT message keys to the
    person thread. Histories are never migrated (linked memory starts at the pairing
    moment).
    """
    person = await _address_person(multichannel)
    if person is not None and len(person.addresses) > 1:
        return _Thread(person_thread_id(person.person_id), person)
    return _Thread(route_thread_id(route.route_name, address), person)


async def resolve_thread_id(route: ConversationRoute, address: str) -> str:
    """The thread the conversation of ``address`` on ``route`` goes by now: the one a message from them keys to."""
    multichannel = await _multichannel_context(route, address=address, accountable=address)
    return (await _resolve_thread(route, multichannel, address)).thread_id


async def resolve_listed_thread(route: ConversationRoute, listed: RouteThreadId | PersonThreadId) -> _Thread | None:
    """The conversation the thread ``listed`` of ``route`` stands for now, with its person.

    A route-keyed thread stands for the conversation its address writes in. A person's thread stands for the person
    the id names or the survivor of the link that absorbed them: their own thread while they hold two addresses or
    more, else their one address's route-keyed thread on ``route``. ``None`` for a person's thread that names nobody,
    is not listed on ``route``, or whose conversation is on another route.
    """
    if isinstance(listed, RouteThreadId):
        address = listed.client_address
        return await _resolve_thread(
            route, await _multichannel_context(route, address=address, accountable=address), address
        )
    found = await listed_person(cache.get_conversations_manager().persons, listed.person_id)
    if found is None or route.route_name not in found.routes:
        return None
    person = found.person
    on_the_route = (person_thread_id(person.person_id), route_thread_id(route.route_name, person.addresses[0].address))
    thread_id = next((thread for thread in written_threads(person) if thread in on_the_route), None)
    return None if thread_id is None else _Thread(thread_id, person)


async def _address_person(multichannel: _Multichannel | None) -> Person | None:
    """The existing person of the sending address, read READ-ONLY; ``None`` with multichannel off."""
    if multichannel is None:
        return None
    return await cache.get_conversations_manager().persons.get_person(
        multichannel.target,
        door=multichannel.door,
        our_identity=multichannel.our_identity,
        address=multichannel.address,
    )


async def _resolve_existing_person(thread_id: str, multichannel: _Multichannel | None) -> Person | None:
    """The EXISTING person of the conversation on ``thread_id``, resolved READ-ONLY.

    A linked-person thread (``bridge:@person:{id}``) names it by id, a person a link absorbed
    resolving to its survivor, otherwise a multichannel route reads it by the sending address.
    No identity is minted, so a thread with no such person carries no person fields — exactly like
    a plain, non-multichannel thread.
    """
    person_id = person_id_of(thread_id)
    if person_id is not None:
        return await cache.get_conversations_manager().persons.get_by_id_or_survivor(person_id)
    return await _address_person(multichannel)


async def _resolve_channel_route(channel: str, our_identity_canonical: str) -> ConversationRoute:
    """The single channel route matching ``(channel, our_identity)`` exactly: its door ``channel:<channel>``.

    Matched by EXACT equality on the canonical address form, the form every route write
    stores. No match raises :class:`ConversationRouteResolutionError`; more than one is a
    corrupt table and raises rather than picking one.
    """
    routes, _ = await cache.get_conversations_manager().list_routes()
    matches = [route for route in routes.values() if answers_for(route, channel, our_identity_canonical)]
    if not matches:
        raise ConversationRouteResolutionError(
            f"no channel route bound to channel {channel!r} identity {our_identity_canonical!r}"
        )
    if len(matches) > 1:
        raise RuntimeError(
            f"conversations: {len(matches)} channel routes claim channel {channel!r} identity "
            f"{our_identity_canonical!r}; the routing table is inconsistent"
        )
    return matches[0]
