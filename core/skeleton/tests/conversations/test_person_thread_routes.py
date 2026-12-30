"""A person thread is listed and torn down on every route its writes recorded, not only its addresses' routes.

An ``/unlink`` takes a route off the person, and a send can land in the person thread on a route
no address names; the person's erase, the erase of a person that absorbed it and a thread delete
each still reach that route. Each case ends with a scan of every store.
"""

from __future__ import annotations

import pytest

from tai42_skeleton.conversations.person_thread import listed_person, written_threads
from tai42_skeleton.operations import conversations as ops

from .conftest import _channel_route
from .linked_erase import (
    LINE,
    LINE_B,
    LINE_B_IDENTITY,
    P1,
    P2,
    Q1,
    Q2,
    P,
    Q,
    assert_clean,
    channel_address,
    leftovers,
    person,
    person_parks,
    person_thread_id,
    states_pg,
    two_address_person,
    world,
)

pytestmark = [
    pytest.mark.usefixtures("door_context", world.__name__, states_pg.__name__),
    pytest.mark.usefixtures("ownership_gate_off"),
]


async def _unlinked_on_line_b(world, person_id: str, first: str, second: str, *, age_days: int) -> list[str]:
    """A person on ``line`` and ``line-b`` whose ``line-b`` address is unlinked after its writes; its ids."""
    ids = await two_address_person(world, person_id, first, second, age_days=age_days)
    await world.lua_env.manager.modes.set_mode(person_thread_id(person_id), "manual")
    await world.persons.detach(person_id, door="channel:twilio", our_identity=LINE_B_IDENTITY, address=second)
    assert await world.persons.thread_routes(person_id) == {LINE.route_name, LINE_B.route_name}
    return ids


async def _thread_gone(world, thread: str, *route_names: str) -> None:
    settings = world.settings
    for route_name in route_names:
        assert await world.redis.exists(settings.keyspace.thread_index_key(route_name, thread)) == 0
        assert await world.redis.zscore(settings.keyspace.route_threads_key(route_name), thread) is None
    assert await world.redis.exists(settings.keyspace.mode_key(thread)) == 0


async def test_a_persons_erase_reaches_the_route_its_own_unlink_took_off_it(world):
    await world.routes(LINE, LINE_B)
    q_ids = await _unlinked_on_line_b(world, Q, Q1, Q2, age_days=0)

    result = await ops.delete_conversation_person(Q)

    assert (result["erased"], result["removed"]) == (True, len(q_ids))
    thread = person_thread_id(Q)
    await _thread_gone(world, thread, LINE.route_name, LINE_B.route_name)
    assert await leftovers(world, Q, *q_ids, threads=(thread,), parks=person_parks(Q)) == {}


async def test_an_erase_reaches_the_route_an_absorbed_person_unlinked_before_the_merge(world):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    q_ids = await _unlinked_on_line_b(world, Q, Q1, Q2, age_days=0)
    assert (await world.link(Q, P)).person_id == P
    assert (await world.persons.read_for_erase(P)).thread_routes[Q] == [LINE.route_name, LINE_B.route_name]

    result = await ops.delete_conversation_person(P)

    assert (result["erased"], result["absorbed_person_ids"]) == (True, [Q])
    assert result["removed"] == len(p_ids) + len(q_ids)
    await _thread_gone(world, person_thread_id(Q), LINE.route_name, LINE_B.route_name)
    await assert_clean(
        world,
        P,
        Q,
        P1,
        P2,
        *p_ids,
        *q_ids,
        threads=(person_thread_id(P), person_thread_id(Q)),
        parks=person_parks(P, Q),
    )


async def test_an_erase_reaches_a_route_only_a_send_to_the_person_used(world):
    old, new = _channel_route("line-w", "+15550007777"), _channel_route("line-w2", "+15550007777")
    await world.routes(LINE_B, old)
    await world.seed(person(P, channel_address(old, P1), channel_address(LINE_B, P2)))
    await ops.delete_conversation_route(old.route_name)
    await world.routes(new)
    sent = await world.ask(P1, f"{P}-ask", our_identity=new.our_identity)
    thread = person_thread_id(P)
    assert (await world.lua_env.store.get_record(sent)).thread_id == thread
    assert await world.redis.zrange(world.settings.keyspace.thread_index_key(new.route_name, thread), 0, -1) == [sent]

    result = await ops.delete_conversation_person(P)

    assert (result["erased"], result["removed"]) == (True, 1)
    await _thread_gone(world, thread, new.route_name)
    await assert_clean(world, P, P1, P2, sent, threads=(thread,))


@pytest.mark.parametrize("named_on", [LINE.route_name, LINE_B.route_name])
async def test_a_thread_delete_of_a_person_thread_reaches_every_recorded_route(world, named_on):
    await world.routes(LINE, LINE_B)
    await world.seed(person(Q, channel_address(LINE, Q1), channel_address(LINE_B, Q2)))
    thread = person_thread_id(Q)
    ids = [
        await world.record(f"{Q}-in-1", LINE, thread, Q1),
        await world.record(f"{Q}-in-2", LINE_B, thread, Q2),
    ]
    await world.lua_env.manager.modes.set_mode(thread, "manual")
    await world.persons.detach(Q, door="channel:twilio", our_identity=LINE_B_IDENTITY, address=Q2)

    result = await ops.delete_conversation_thread(named_on, thread)

    assert result["removed"] == len(ids)
    await _thread_gone(world, thread, LINE.route_name, LINE_B.route_name)
    assert [message_id for message_id in ids if await world.lua_env.store.get_record(message_id)] == []


async def test_a_person_writes_in_their_own_thread_from_two_addresses_and_in_the_addresss_from_one(world):
    first, second = channel_address(LINE, P1), channel_address(LINE_B, P2)
    assert written_threads(person(P, first, second)) == [person_thread_id(P)]
    both_routes = first.model_copy(update={"routes": [LINE.route_name, LINE_B.route_name]})
    assert written_threads(person(P, both_routes)) == [f"bridge:line:{P1}", f"bridge:line-b:{P1}"]


async def test_a_listed_thread_names_its_person_on_every_route_after_an_unlink(world):
    await world.routes(LINE, LINE_B)
    await _unlinked_on_line_b(world, P, P1, P2, age_days=0)
    listed = await listed_person(world.persons, P)
    assert listed is not None
    assert [address.address for address in listed.person.addresses] == [P1]
    assert listed.routes == {LINE.route_name, LINE_B.route_name}


async def test_an_absorbed_persons_listed_thread_names_the_survivor(world):
    await world.routes(LINE, LINE_B)
    await two_address_person(world, P, P1, P2, age_days=2)
    await two_address_person(world, Q, Q1, Q2, age_days=1)
    survivor = await world.link(P, Q)
    absorbed = Q if survivor.person_id == P else P
    listed = await listed_person(world.persons, absorbed)
    assert listed is not None
    assert listed.person == survivor
    assert listed.routes == {LINE.route_name, LINE_B.route_name}


async def test_an_unknown_id_lists_no_person(world):
    assert await listed_person(world.persons, "nobody") is None
