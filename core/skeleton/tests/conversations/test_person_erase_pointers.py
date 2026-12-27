"""A person erase given an id a link absorbed, and the absorbed-into pointer that names its survivor.

An absorbed id is refused with a 409 naming the person whose erase clears it, whether the link
landed before the call, along a chain or before an unlink. A dangling pointer is loud. A
``delete-person`` call of an absorbed id holding that id's thread, and a redeem's park re-key
landing during the survivor's erase, each leave nothing behind.
"""

from __future__ import annotations

import asyncio
import re

import pytest
from tai42_kit.time_testing import WAIT_TIMEOUT_S, in_virtual_time

from tai42_skeleton.conversations.caps import ThreadBusyError, get_turn_caps
from tai42_skeleton.interactions import helper as interactions_helper
from tai42_skeleton.interactions.helper import rekey_park_subjects
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.errors import ConflictError

from .._fakes.configuration_race import Pause
from .conftest import pause_call
from .linked_erase import (
    LINE,
    LINE_B,
    LINE_IDENTITY,
    P1,
    P2,
    Q1,
    Q2,
    R1,
    R2,
    S1,
    S2,
    P,
    Q,
    R,
    S,
    absorbed_into_pointer,
    absorbed_into_refusal,
    assert_clean,
    person_parks,
    person_thread_id,
    person_threads,
    states_pg,
    two_address_person,
    world,
)

pytestmark = pytest.mark.usefixtures("door_context", world.__name__, states_pg.__name__)


async def _snapshot(world) -> tuple:
    """Every conversations key with its value, the states rows and the standing parks of P and S."""
    parks = {park: await world.park_stands(park) for park in person_parks(P, S)}
    return await world.dump(), sorted(world.states_pg.records), parks


def _gone(person_id: str) -> dict:
    return {"person_id": person_id, "removed": 0, "erased": False, "states_erased": 0, "absorbed_person_ids": []}


async def test_an_id_absorbed_before_the_call_is_refused_naming_its_survivor_with_nothing_touched(
    world,
    monkeypatch,
):
    await world.routes(LINE, LINE_B)
    await two_address_person(world, S, S1, S2, age_days=2)
    await two_address_person(world, P, P1, P2, age_days=1)
    assert (await world.persons.merge(P, S)).person_id == S
    caps = get_turn_caps()
    reserved: list[str] = []
    monkeypatch.setattr(caps, "reserve_thread_slot", reserved.append)
    before = await _snapshot(world)

    with pytest.raises(ConflictError) as refused:
        await ops.delete_conversation_person(P)

    assert str(refused.value) == absorbed_into_refusal(P, S)
    assert refused.value.extra == {"absorbed_into_person_id": S}
    assert reserved == []
    assert await _snapshot(world) == before
    assert world.saver.deleted == []
    assert all(before[2].values())


async def test_every_id_of_a_chain_points_at_its_last_survivor_until_its_erase(world):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=2)
    q_ids = await two_address_person(world, Q, Q1, Q2, age_days=1)
    r_ids = await two_address_person(world, R, R1, R2, age_days=0)
    assert (await world.link(R, Q)).person_id == Q
    assert (await world.link(Q, P)).person_id == P
    assert (await absorbed_into_pointer(world, R), await absorbed_into_pointer(world, Q)) == (P, P)
    assert {(await world.persons.get_by_id_or_survivor(each)).person_id for each in (R, Q, P)} == {P}
    for absorbed_id in (R, Q):
        with pytest.raises(ConflictError) as refused:
            await ops.delete_conversation_person(absorbed_id)
        assert (str(refused.value), refused.value.extra) == (
            absorbed_into_refusal(absorbed_id, P),
            {"absorbed_into_person_id": P},
        )

    result = await ops.delete_conversation_person(P)

    assert (result["erased"], result["absorbed_person_ids"]) == (True, [Q, R])
    assert (await absorbed_into_pointer(world, R), await absorbed_into_pointer(world, Q)) == (None, None)
    assert [await world.persons.get_by_id_or_survivor(each) for each in (R, Q, P)] == [None, None, None]
    assert await ops.delete_conversation_person(R) == _gone(R)
    await assert_clean(
        world,
        P,
        Q,
        R,
        P1,
        P2,
        Q1,
        Q2,
        R1,
        R2,
        *p_ids,
        *q_ids,
        *r_ids,
        threads=person_threads(P, Q, R),
        parks=person_parks(P, Q, R),
    )


async def test_an_unlink_after_the_merge_keeps_the_pointer_and_the_fresh_person_erases_on_its_own(
    world,
):
    await world.routes(LINE, LINE_B)
    await two_address_person(world, S, S1, S2, age_days=2)
    await two_address_person(world, P, P1, P2, age_days=1)
    assert (await world.link(P, S)).person_id == S
    fresh = await world.persons.detach(S, door="channel:twilio", our_identity=LINE_IDENTITY, address=P1)

    assert await absorbed_into_pointer(world, P) == S
    with pytest.raises(ConflictError) as refused:
        await ops.delete_conversation_person(P)
    assert (str(refused.value), refused.value.extra) == (absorbed_into_refusal(P, S), {"absorbed_into_person_id": S})
    assert await absorbed_into_pointer(world, fresh.person_id) is None

    result = await ops.delete_conversation_person(fresh.person_id)

    assert (result["erased"], result["absorbed_person_ids"]) == (True, [])
    assert await world.persons.get_by_id(S) is not None
    assert await absorbed_into_pointer(world, P) == S


async def test_a_stale_id_and_an_id_that_never_existed_answer_nothing_erased(world):
    await world.routes(LINE, LINE_B)
    await two_address_person(world, P, P1, P2, age_days=1)
    assert (await ops.delete_conversation_person(P))["erased"] is True
    never = "z0000009"

    assert await ops.delete_conversation_person(P) == _gone(P)
    assert await ops.delete_conversation_person(never) == _gone(never)
    for person_id in (P, never):
        assert await world.redis.exists(world.settings.keyspace.person_absorbed_into_key(person_id)) == 0


async def test_a_dangling_pointer_is_loud_and_the_erase_touches_nothing(world, monkeypatch):
    await world.routes(LINE, LINE_B)
    await two_address_person(world, P, P1, P2, age_days=1)
    await world.redis.set(world.settings.keyspace.person_absorbed_into_key(P), "x-gone")
    message = re.escape(repr(P)) + ".*" + re.escape(repr("x-gone"))
    with pytest.raises(RuntimeError, match=message):
        await world.persons.read_for_erase(P)
    caps = get_turn_caps()
    reserved: list[str] = []
    monkeypatch.setattr(caps, "reserve_thread_slot", reserved.append)
    before = await world.dump(), sorted(world.states_pg.records)

    with pytest.raises(RuntimeError, match=message):
        await ops.delete_conversation_person(P)

    assert (await world.dump(), sorted(world.states_pg.records)) == before
    assert reserved == []
    assert world.saver.deleted == []
    assert await world.park_stands(f"{P}-park-thread")


class _HoldSpy:
    """Records each thread the erase asks ``hold_thread`` for, and when it asked for the watched one."""

    def __init__(self, monkeypatch, watched: str) -> None:
        caps = get_turn_caps()
        real = caps.hold_thread
        self.reached = asyncio.Event()

        def _hold(thread_id, **kwargs):
            if thread_id == watched:
                self.reached.set()
            return real(thread_id, **kwargs)

        monkeypatch.setattr(caps, "hold_thread", _hold)


async def _q_call_paused_after_its_pointer_read(world, monkeypatch) -> tuple[asyncio.Future, Pause]:
    """A ``delete-person Q`` started before Q is linked into P, paused under Q's FIFO after its pointer read."""
    marking = pause_call(monkeypatch, world.persons, "mark_erasing", when=lambda person_id: person_id == Q)
    call = asyncio.ensure_future(ops.delete_conversation_person(Q))
    await asyncio.wait_for(marking.reached.wait(), WAIT_TIMEOUT_S)
    assert (await world.link(Q, P)).person_id == P
    reading = pause_call(
        monkeypatch, world.persons, "read_for_erase", after=True, when=lambda person_id: person_id == Q
    )
    marking.release()
    await asyncio.wait_for(reading.reached.wait(), WAIT_TIMEOUT_S)
    return call, reading


@in_virtual_time
async def test_an_erase_waits_out_a_delete_person_call_holding_an_absorbed_thread(world, monkeypatch):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    q_ids = await two_address_person(world, Q, Q1, Q2, age_days=0)
    q_call, reading = await _q_call_paused_after_its_pointer_read(world, monkeypatch)
    holding = _HoldSpy(monkeypatch, person_thread_id(Q))

    erase = asyncio.ensure_future(ops.delete_conversation_person(P))
    await asyncio.wait_for(holding.reached.wait(), WAIT_TIMEOUT_S)
    await asyncio.sleep(0.2)
    assert not erase.done()
    reading.release()

    with pytest.raises(ConflictError) as refused:
        await asyncio.wait_for(q_call, WAIT_TIMEOUT_S)
    assert str(refused.value) == absorbed_into_refusal(Q, P)
    result = await asyncio.wait_for(erase, WAIT_TIMEOUT_S)

    assert (result["erased"], result["absorbed_person_ids"]) == (True, [Q])
    await assert_clean(
        world, P, Q, P1, P2, Q1, Q2, *p_ids, *q_ids, threads=person_threads(P, Q), parks=person_parks(P, Q)
    )


async def test_an_erase_behind_a_delete_person_call_past_the_bound_is_the_503_with_its_mark_gone(
    world,
    monkeypatch,
):
    await world.routes(LINE, LINE_B)
    await two_address_person(world, P, P1, P2, age_days=1)
    await two_address_person(world, Q, Q1, Q2, age_days=0)
    q_call, reading = await _q_call_paused_after_its_pointer_read(world, monkeypatch)
    caps = get_turn_caps()
    current = caps.settings.model_copy(update={"sync_door_wait_seconds": 0.1})
    monkeypatch.setattr(caps, "_settings", lambda: current)
    caps.reconfigure()

    with pytest.raises(ThreadBusyError, match=re.escape(person_thread_id(Q))) as refused:
        await asyncio.wait_for(ops.delete_conversation_person(P), WAIT_TIMEOUT_S)

    assert refused.value.status == 503
    assert await world.redis.exists(world.settings.keyspace.person_erasing_key(P)) == 0
    assert await world.persons.get_by_id(P) is not None
    reading.release()
    with pytest.raises(ConflictError):
        await asyncio.wait_for(q_call, WAIT_TIMEOUT_S)


@pytest.mark.parametrize("rekeyed", ["before_the_absorbed_cancel", "between_the_cancels", "after_both_cancels"])
async def test_a_redeems_park_rekey_during_the_survivors_erase_leaves_no_park(world, monkeypatch, rekeyed):
    await world.routes(LINE, LINE_B)
    s_ids = await two_address_person(world, S, S1, S2, age_days=2)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    # The redeem's merge has landed; its re-key of P's parks onto S is still to run.
    assert (await world.persons.merge(P, S)).person_id == S
    watched = person_thread_id(P if rekeyed == "before_the_absorbed_cancel" else S)
    cancelling = pause_call(
        monkeypatch,
        interactions_helper,
        "cancel_parks_for_thread",
        after=rekeyed == "after_both_cancels",
        when=lambda thread_id, **_kwargs: thread_id == watched,
    )
    erase = asyncio.ensure_future(ops.delete_conversation_person(S))
    await asyncio.wait_for(cancelling.reached.wait(), WAIT_TIMEOUT_S)

    await rekey_park_subjects([("person", P, S), ("thread", person_thread_id(P), person_thread_id(S))])
    cancelling.release()
    result = await asyncio.wait_for(erase, WAIT_TIMEOUT_S)

    assert (result["erased"], result["absorbed_person_ids"]) == (True, [P])
    assert [park for park in person_parks(P, S) if await world.park_stands(park)] == []
    assert world.interaction_keys_naming(P, S, *person_threads(P, S)) == []
    await assert_clean(
        world, S, P, S1, S2, P1, P2, *s_ids, *p_ids, threads=person_threads(S, P), parks=person_parks(S, P)
    )
