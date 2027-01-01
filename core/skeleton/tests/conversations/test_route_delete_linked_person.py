"""A route's delete ends what is the route's alone in a linked person's thread.

The person writes in one thread from every route their addresses name, so its hold, its stated language and
the questions asked on the other routes outlive the delete of one route. The stores run the real script text
on ``fakeredis[lua]``.
"""

from __future__ import annotations

import pytest
from tai42_contract.conversations import ConversationRoute
from tai42_contract.interactions import DeliveryAddress

from tai42_skeleton.conversations.completion_target import DELIVER_TOOL_COMPLETION_NAME
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.thread_ids import person_thread_id, route_thread_id
from tai42_skeleton.operations import conversations as ops

from .linked_erase import (
    LINE,
    LINE_B,
    P1,
    P2,
    Q1,
    Q2,
    P,
    Q,
    World,
    _park_request,
    channel_address,
    person,
    states_pg,
    world,
)

pytestmark = [
    pytest.mark.usefixtures("door_context", world.__name__, states_pg.__name__),
    pytest.mark.usefixtures("ownership_gate_off"),
]

THREAD = person_thread_id(P)


async def _asked_on(world: World, interaction_id: str, route: ConversationRoute, address: str, thread: str) -> None:
    """A question a tool turn of ``address`` on ``route`` parked in ``thread``."""
    store, fake = world.parks
    asked = DeliveryAddress(
        tool=DELIVER_TOOL_COMPLETION_NAME,
        context={"route_name": route.route_name, "client_address": address, "message_id": f"m-{interaction_id}"},
    )
    await store.add(
        fake,
        _park_request(store, interaction_id, None),
        idle_ttl=86400,
        continuation_fingerprint="fp-1",
        thread_id=thread,
        delivery=asked,
    )


async def _held_person(world: World, *standing: ConversationRoute) -> None:
    """A person linked on ``line`` and ``line-b``, their thread held and its language stated; ``standing`` stand."""
    await world.routes(*standing)
    await world.seed(person(P, channel_address(LINE, P1), channel_address(LINE_B, P2), age_days=1))
    await world.record("in-1", LINE, THREAD, P1)
    await _hold(world, THREAD)


async def _hold(world: World, thread: str) -> None:
    await world.lua_env.manager.modes.set_mode(thread, "manual")
    await world.lua_env.store.set_thread_locale(thread, "de")


async def _kept(world: World, thread: str) -> tuple[str | None, str | None]:
    """The hold and the stated language of ``thread``."""
    return await world.lua_env.manager.modes.get_mode(thread), await world.lua_env.store.get_thread_locale(thread)


async def _listed_on(world: World, route: ConversationRoute) -> tuple[list[str], int]:
    """The threads ``route`` lists, and whether it still indexes the person's."""
    index = world.settings.keyspace.thread_index_key(route.route_name, THREAD)
    return await world.lua_env.store.route_thread_ids(route.route_name), await world.redis.exists(index)


async def test_the_delete_of_one_route_leaves_a_linked_person_what_they_have_on_another(world):
    await _held_person(world, LINE, LINE_B)
    await world.record("in-2", LINE_B, THREAD, P2)
    await _asked_on(world, "on-line", LINE, P1, THREAD)
    await _asked_on(world, "on-line-b", LINE_B, P2, THREAD)

    assert (await ops.delete_conversation_route(LINE.route_name))["removed"] is True

    assert await _kept(world, THREAD) == ("manual", "de")
    assert [await world.park_stands(asked) for asked in ("on-line", "on-line-b")] == [False, True]
    assert await _listed_on(world, LINE) == ([], 0)
    assert await _listed_on(world, LINE_B) == ([THREAD], 1)

    assert (await ops.delete_conversation_route(LINE_B.route_name))["removed"] is True

    assert await _kept(world, THREAD) == (None, None)
    assert await world.park_stands("on-line-b") is False
    assert await _listed_on(world, LINE_B) == ([], 0)


async def test_a_question_is_withdrawn_by_the_route_it_was_asked_on_not_by_where_the_person_last_wrote(world):
    await _held_person(world, LINE, LINE_B)
    await _asked_on(world, "on-line", LINE, P1, THREAD)
    await world.record("in-2", LINE_B, THREAD, P2)
    await _asked_on(world, "on-line-b", LINE_B, P2, THREAD)
    await world.record("in-3", LINE, THREAD, P1)

    await ops.delete_conversation_route(LINE_B.route_name)
    assert [await world.park_stands(asked) for asked in ("on-line", "on-line-b")] == [True, False]

    await ops.delete_conversation_route(LINE.route_name)
    assert await world.park_stands("on-line") is False


async def test_a_standing_route_the_person_has_not_written_on_yet_keeps_the_hold(world):
    await _held_person(world, LINE, LINE_B)

    await ops.delete_conversation_route(LINE.route_name)

    assert await _listed_on(world, LINE_B) == ([], 0)
    assert await _kept(world, THREAD) == ("manual", "de")


async def test_an_address_on_a_route_that_is_gone_keeps_nothing(world):
    await _held_person(world, LINE)

    await ops.delete_conversation_route(LINE.route_name)

    assert await _kept(world, THREAD) == (None, None)


async def test_a_thread_whose_person_a_link_absorbed_goes_with_its_route(world):
    absorbed = person_thread_id(Q)
    await _held_person(world, LINE, LINE_B)
    await world.seed(person(Q, channel_address(LINE, Q1), channel_address(LINE_B, Q2)))
    await world.record("in-q", LINE, absorbed, Q1)
    assert (await world.link(Q, P)).person_id == P
    await _hold(world, absorbed)

    await ops.delete_conversation_route(LINE.route_name)

    assert await _kept(world, absorbed) == (None, None)
    assert await _kept(world, THREAD) == ("manual", "de")


async def test_a_route_keyed_thread_goes_whole_with_its_route(world):
    thread = route_thread_id(LINE.route_name, P1)
    await world.routes(LINE, LINE_B)
    await world.record("in-1", LINE, thread, P1)
    await _hold(world, thread)
    await _asked_on(world, "on-line", LINE, P1, thread)
    await world.park("background", thread)

    await ops.delete_conversation_route(LINE.route_name)

    assert await _kept(world, thread) == (None, None)
    assert [await world.park_stands(asked) for asked in ("on-line", "background")] == [False, False]


@pytest.mark.parametrize("finished_by", ["the delete's retry", "a route taking the name"])
async def test_a_stopped_delete_is_finished_with_the_linked_persons_hold_kept(world, monkeypatch, finished_by):
    await _held_person(world, LINE, LINE_B)
    await _asked_on(world, "on-line-b", LINE_B, P2, THREAD)

    async def _lost(self, route_name):
        raise ConnectionError("the store dropped the connection")

    with monkeypatch.context() as failing:
        failing.setattr(ConversationRecordStore, "drop_route_threads", _lost)
        with pytest.raises(ConnectionError):
            await ops.delete_conversation_route(LINE.route_name)
    assert await _listed_on(world, LINE) == ([THREAD], 1)

    if finished_by == "the delete's retry":
        assert await ops.delete_conversation_route(LINE.route_name) == {"removed": False, "route_name": "line"}
    else:
        await world.lua_env.manager.put_route(LINE)

    assert await _listed_on(world, LINE) == ([], 0)
    assert await _kept(world, THREAD) == ("manual", "de")
    assert await world.park_stands("on-line-b") is True
