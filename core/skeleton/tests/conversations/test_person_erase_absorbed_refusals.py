"""A person erase over the persons it absorbed when it is refused, interrupted or raced.

A failure after an absorbed person was cleared, a link landing just before the mark, a turn in
flight in an absorbed person's thread, a send to it still going out, and a turn on it holding its
lock while it waits for a gate slot. Each case that finishes ends with a scan of every store.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import re

import pytest
from tai42_contract.errors import UnavailableError
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until

from tai42_skeleton.app import instance
from tai42_skeleton.conversations.caps import ThreadBusyError, get_turn_caps
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.conversations import threads_delete as threads_delete_module
from tai42_skeleton.operations.errors import ConflictError

from .conftest import (
    fail_person_state_erase_once,
    pause_call,
)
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
    answer_newest_turn,
    assert_clean,
    person_parks,
    person_thread_id,
    person_threads,
    record_thread_reservations,
    route_thread_id,
    scheduled,
    standing_records,
    states_pg,
    two_address_person,
    world,
)

pytestmark = pytest.mark.usefixtures("door_context", world.__name__, states_pg.__name__)


def _in_flight(absorbed_id: str) -> str:
    return (
        f"conversation person {P!r} has a turn in flight in thread {person_thread_id(absorbed_id)!r}; "
        "retry once it drains"
    )


async def _exists(world, key: str) -> bool:
    return await world.redis.exists(key) == 1


async def _entries(world, person_id: str) -> list[str]:
    return sorted(await world.redis.smembers(world.settings.keyspace.person_absorbed_key(person_id)))


async def _lapsed(world, message_id: str) -> str:
    """Lapse an accepted intake's lease, as before its turn took it; answers the lease to put back."""
    key = world.settings.keyspace.record_key(message_id)
    lease = await world.redis.hget(key, "intake_claim")
    token, _sep, _expiry = lease.partition(":")
    await world.redis.hset(key, "intake_claim", f"{token}:0")
    return lease


async def _taken(world, message_id: str, lease: str) -> None:
    """The intake's lease taken again: its turn is live in its thread."""
    await world.redis.hset(world.settings.keyspace.record_key(message_id), "intake_claim", lease)


async def _accepted(scheduled, address: str, provider_message_id: str) -> str:
    """An inbound from ``address`` on ``line``, accepted with its turn not yet run."""
    return await intake_module.accept(
        "twilio",
        LINE_IDENTITY,
        address,
        address,
        "hi",
        provider_message_id,
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )


def _tight_caps(monkeypatch, **bounds) -> None:
    """Run this worker's turn caps on the current settings with ``bounds`` changed."""
    caps = get_turn_caps()
    current = caps.settings.model_copy(update=bounds)
    monkeypatch.setattr(caps, "_settings", lambda: current)
    caps.reconfigure()


async def test_an_interrupted_erase_with_an_absorbed_person_is_finished_by_its_retry(world, monkeypatch):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    q_ids = await two_address_person(world, Q, Q1, Q2, age_days=0)
    assert (await world.link(Q, P)).person_id == P
    fail_person_state_erase_once(monkeypatch)

    with pytest.raises(RuntimeError, match="the states store is unreachable"):
        await ops.delete_conversation_person(P)

    settings = world.settings
    assert await _exists(world, settings.keyspace.person_key(P))
    assert await _exists(world, settings.keyspace.person_erasing_key(P))
    assert await _entries(world, P) == [Q]
    assert await standing_records(world, q_ids) == []
    assert person_thread_id(Q) in world.saver.deleted

    result = await ops.delete_conversation_person(P)

    assert (result["erased"], result["absorbed_person_ids"]) == (True, [Q])
    assert not await _exists(world, settings.keyspace.person_absorbed_key(P))
    await assert_clean(
        world, P, Q, P1, P2, Q1, Q2, *p_ids, *q_ids, threads=person_threads(P, Q), parks=person_parks(P, Q)
    )


async def test_a_link_landing_just_before_the_mark_is_erased_with_the_person(world, monkeypatch):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    q_ids = await two_address_person(world, Q, Q1, Q2, age_days=0)
    marking = pause_call(monkeypatch, world.persons, "mark_erasing")
    erase = asyncio.ensure_future(ops.delete_conversation_person(P))
    await asyncio.wait_for(marking.reached.wait(), WAIT_TIMEOUT_S)
    assert (await world.link(Q, P)).person_id == P
    marking.release()

    result = await asyncio.wait_for(erase, WAIT_TIMEOUT_S)

    assert (result["erased"], result["absorbed_person_ids"]) == (True, [Q])
    await assert_clean(
        world, P, Q, P1, P2, Q1, Q2, *p_ids, *q_ids, threads=person_threads(P, Q), parks=person_parks(P, Q)
    )


async def test_a_person_merged_away_before_its_mark_is_refused_and_its_survivor_erases_both(
    world,
    monkeypatch,
):
    await world.routes(LINE, LINE_B)
    s_ids = await two_address_person(world, S, S1, S2, age_days=2)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    q_ids = await two_address_person(world, Q, Q1, Q2, age_days=0)
    assert (await world.link(Q, P)).person_id == P
    marking = pause_call(monkeypatch, world.persons, "mark_erasing")
    erase = asyncio.ensure_future(ops.delete_conversation_person(P))
    await asyncio.wait_for(marking.reached.wait(), WAIT_TIMEOUT_S)
    assert (await world.link(P, S)).person_id == S
    marking.release()

    with pytest.raises(ConflictError) as refused:
        await asyncio.wait_for(erase, WAIT_TIMEOUT_S)

    assert (str(refused.value), refused.value.extra) == (absorbed_into_refusal(P, S), {"absorbed_into_person_id": S})
    assert await standing_records(world, [*p_ids, *q_ids]) == [*p_ids, *q_ids]
    assert world.saver.deleted == []
    assert await _entries(world, S) == [P, Q]
    assert (await absorbed_into_pointer(world, P), await absorbed_into_pointer(world, Q)) == (S, S)
    with pytest.raises(ConflictError) as q_refused:
        await ops.delete_conversation_person(Q)
    assert (str(q_refused.value), q_refused.value.extra) == (
        absorbed_into_refusal(Q, S),
        {"absorbed_into_person_id": S},
    )

    result = await ops.delete_conversation_person(S)

    assert (result["erased"], result["absorbed_person_ids"]) == (True, [P, Q])
    assert (await absorbed_into_pointer(world, P), await absorbed_into_pointer(world, Q)) == (None, None)
    await assert_clean(
        world,
        S,
        P,
        Q,
        S1,
        S2,
        P1,
        P2,
        Q1,
        Q2,
        *s_ids,
        *p_ids,
        *q_ids,
        threads=person_threads(S, P, Q),
        parks=person_parks(S, P, Q),
    )


async def _p_absorbed_q_and_r(world, scheduled) -> tuple[list[str], str, str]:
    """P absorbed Q and R by two links; R's inbound accepted into its own thread before them, its
    lease lapsed. Answers every message id, the inbound's and the lease to put back."""
    await world.routes(LINE, LINE_B)
    ids = [
        *await two_address_person(world, P, P1, P2, age_days=2),
        *await two_address_person(world, Q, Q1, Q2, age_days=1),
        *await two_address_person(world, R, R1, R2, age_days=0),
    ]
    pending = await _accepted(scheduled, R1, "PID-R1")
    assert [intake.thread_id for intake in scheduled] == [person_thread_id(R)]
    lease = await _lapsed(world, pending)
    assert (await world.link(Q, P)).person_id == P
    assert (await world.link(R, P)).person_id == P
    return ids, pending, lease


@pytest.mark.usefixtures(scheduled.__name__)
async def test_a_turn_live_in_an_absorbed_thread_after_the_early_checks_refuses_and_a_retry_finishes(
    world,
    monkeypatch,
    scheduled,
):
    ids, pending, lease = await _p_absorbed_q_and_r(world, scheduled)
    settings = world.settings
    recorded_routes = await world.redis.smembers(settings.keyspace.person_thread_routes_key(P))
    assert recorded_routes == {LINE.route_name, LINE_B.route_name}
    clearing = pause_call(
        monkeypatch,
        threads_delete_module,
        "_clear_absorbed_thread",
        when=lambda _person, absorbed_id, _routes, _caps: absorbed_id == R,
    )
    erase = asyncio.ensure_future(ops.delete_conversation_person(P))
    await asyncio.wait_for(clearing.reached.wait(), WAIT_TIMEOUT_S)
    await _taken(world, pending, lease)
    clearing.release()

    with pytest.raises(ConflictError, match=re.escape(_in_flight(R))):
        await asyncio.wait_for(erase, WAIT_TIMEOUT_S)

    assert not await _exists(world, settings.keyspace.person_erasing_key(P))
    assert await _exists(world, settings.keyspace.person_key(P))
    assert await _entries(world, P) == [Q, R]
    assert await world.redis.smembers(settings.keyspace.person_thread_routes_key(P)) == recorded_routes
    assert await standing_records(world, [i for i in ids if i.startswith(Q)]) == []
    assert await world.lua_env.store.get_record(pending) is not None
    await answer_newest_turn(world, scheduled)

    result = await ops.delete_conversation_person(P)

    assert (result["erased"], result["absorbed_person_ids"]) == (True, [Q, R])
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
        *ids,
        pending,
        threads=person_threads(P, Q, R),
        parks=person_parks(P, Q, R),
    )


@pytest.mark.usefixtures(scheduled.__name__)
async def test_an_unsettled_save_after_the_persons_own_teardown_keeps_the_mark_and_a_retry_finishes(
    world,
    monkeypatch,
    scheduled,
):
    ids, pending, _lease = await _p_absorbed_q_and_r(world, scheduled)
    await answer_newest_turn(world, scheduled)
    service = instance.app._states_service
    real_drain = service.drain_saves_for_erase
    drains: list[str] = []

    async def _unsettled_once(target_kind, target_name, subjects):
        drains.append(target_name)
        if len(drains) == 1:
            return ["a pending save of 'assistant_memory' is unsettled"]
        return await real_drain(target_kind, target_name, subjects)

    monkeypatch.setattr(service, "drain_saves_for_erase", _unsettled_once)

    with pytest.raises(UnavailableError, match="pending saves are unsettled"):
        await ops.delete_conversation_person(P)

    settings = world.settings
    assert await _exists(world, settings.keyspace.person_erasing_key(P))
    assert await _exists(world, settings.keyspace.person_key(P))
    assert await standing_records(world, ids) == []
    marks: list[bool] = []
    real_mark = world.persons.mark_erasing

    async def _mark_spy(person_id: str) -> bool:
        marks.append(await real_mark(person_id))
        return marks[-1]

    monkeypatch.setattr(world.persons, "mark_erasing", _mark_spy)

    result = await ops.delete_conversation_person(P)

    assert marks == [True]
    assert (result["erased"], result["absorbed_person_ids"]) == (True, [Q, R])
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
        *ids,
        pending,
        threads=person_threads(P, Q, R),
        parks=person_parks(P, Q, R),
    )


@pytest.mark.usefixtures(scheduled.__name__)
async def test_a_turn_in_flight_in_an_absorbed_thread_refuses_the_erase_before_its_fifo(
    world,
    monkeypatch,
    scheduled,
):
    await world.routes(LINE, LINE_B)
    await two_address_person(world, P, P1, P2, age_days=1)
    await two_address_person(world, Q, Q1, Q2, age_days=0)
    await _accepted(scheduled, Q1, "PID-Q1")
    assert [intake.thread_id for intake in scheduled] == [person_thread_id(Q)]
    assert (await world.link(Q, P)).person_id == P
    reserved = record_thread_reservations(monkeypatch, get_turn_caps())

    with pytest.raises(ConflictError, match=re.escape(_in_flight(Q))):
        await ops.delete_conversation_person(P)

    assert reserved == []
    assert not await _exists(world, world.settings.keyspace.person_erasing_key(P))


async def test_a_row_gone_after_the_mark_raises_and_leaves_the_mark(world, monkeypatch):
    await world.routes(LINE, LINE_B)
    await two_address_person(world, P, P1, P2, age_days=0)
    real_read = world.persons.read_for_erase
    reads: list[str] = []

    async def _row_gone_after_the_first(person_id: str):
        reads.append(person_id)
        read = await real_read(person_id)
        return read if len(reads) == 1 else dataclasses.replace(read, person=None)

    monkeypatch.setattr(world.persons, "read_for_erase", _row_gone_after_the_first)

    with pytest.raises(RuntimeError, match=re.escape(f"person {P!r} lost its row after its erase mark was set")):
        await ops.delete_conversation_person(P)

    assert reads == [P, P]
    assert await _exists(world, world.settings.keyspace.person_erasing_key(P))


@pytest.mark.usefixtures(scheduled.__name__)
async def test_a_turn_live_in_an_absorbed_thread_after_the_early_check_gives_the_person_back(
    world,
    monkeypatch,
    scheduled,
):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    await two_address_person(world, Q, Q1, Q2, age_days=0)
    pending = await _accepted(scheduled, Q1, "PID-Q1")
    lease = await _lapsed(world, pending)
    survivor = await world.link(Q, P)
    index = await world.index()
    absorbed_ids = await world.redis.smembers(world.settings.keyspace.person_absorbed_key(P))
    states = world.states_naming(P, person_thread_id(P))
    marking = pause_call(monkeypatch, world.persons, "mark_erasing")
    erase = asyncio.ensure_future(ops.delete_conversation_person(P))
    await asyncio.wait_for(marking.reached.wait(), WAIT_TIMEOUT_S)
    await _taken(world, pending, lease)
    marking.release()

    with pytest.raises(ConflictError) as refused:
        await asyncio.wait_for(erase, WAIT_TIMEOUT_S)

    assert str(refused.value) == _in_flight(Q)
    assert not await _exists(world, world.settings.keyspace.person_erasing_key(P))
    assert await world.persons.get_by_id(P) == survivor
    assert await standing_records(world, p_ids) == p_ids
    assert world.states_naming(P, person_thread_id(P)) == states
    assert await world.redis.smembers(world.settings.keyspace.person_absorbed_key(P)) == absorbed_ids
    assert await world.index() == index
    assert set(index.values()) == {P}


async def test_a_turn_holding_an_absorbed_thread_past_the_bound_is_the_503_and_gives_the_person_back(
    world,
    monkeypatch,
):
    await world.routes(LINE, LINE_B)
    await two_address_person(world, P, P1, P2, age_days=1)
    await two_address_person(world, Q, Q1, Q2, age_days=0)
    survivor = await world.link(Q, P)
    _tight_caps(monkeypatch, sync_door_wait_seconds=0.1)
    caps = get_turn_caps()
    held, release = asyncio.Event(), asyncio.Event()

    async def _turn() -> None:
        caps.reserve_thread_slot(person_thread_id(Q))
        async with caps.run_reserved(person_thread_id(Q)):
            held.set()
            await park_until(release)

    turn = asyncio.ensure_future(_turn())
    await asyncio.wait_for(held.wait(), WAIT_TIMEOUT_S)

    with pytest.raises(ThreadBusyError, match=re.escape(person_thread_id(Q))) as refused:
        await asyncio.wait_for(ops.delete_conversation_person(P), WAIT_TIMEOUT_S)

    assert refused.value.status == 503
    assert not await _exists(world, world.settings.keyspace.person_erasing_key(P))
    assert await world.persons.get_by_id(P) == survivor
    release.set()
    await asyncio.wait_for(turn, WAIT_TIMEOUT_S)


async def test_a_send_to_an_absorbed_thread_still_going_out_is_deleted_at_its_end(world, caplog):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    q_ids = await two_address_person(world, Q, Q1, Q2, age_days=0)
    held = await world.held_send(Q1)
    assert (await world.lua_env.store.get_record(held.message_id)).thread_id == person_thread_id(Q)
    assert (await world.link(Q, P)).person_id == P

    result = await ops.delete_conversation_person(P)

    assert (result["erased"], result["absorbed_person_ids"]) == (True, [Q])
    with caplog.at_level(logging.WARNING):
        await held.fail()
    assert await world.lua_env.store.get_record(held.message_id) is None
    assert any(record.levelname == "WARNING" and held.message_id in record.getMessage() for record in caplog.records)
    await assert_clean(
        world,
        P,
        Q,
        P1,
        P2,
        Q1,
        Q2,
        *p_ids,
        *q_ids,
        held.message_id,
        threads=person_threads(P, Q),
        parks=person_parks(P, Q),
    )


async def test_a_send_to_an_absorbed_thread_completing_after_the_erase_lands_in_its_addresss_own_thread(
    world,
):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    q_ids = await two_address_person(world, Q, Q1, Q2, age_days=0)
    held = await world.held_send(Q1)
    assert (await world.link(Q, P)).person_id == P
    assert (await ops.delete_conversation_person(P))["absorbed_person_ids"] == [Q]

    await held.answer(Q1, LINE_IDENTITY)

    landed = await world.lua_env.store.get_record(held.message_id)
    assert landed.thread_id == route_thread_id(LINE.route_name, Q1)
    await assert_clean(
        world,
        P,
        Q,
        *p_ids,
        *q_ids,
        threads=person_threads(P, Q),
        parks=person_parks(P, Q),
        standing=(held.message_id,),
    )


async def test_a_turn_waiting_for_the_gate_on_an_absorbed_thread_is_the_503_then_runs_and_a_retry_finishes(
    world,
    monkeypatch,
):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    q_ids = await two_address_person(world, Q, Q1, Q2, age_days=0)
    assert (await world.link(Q, P)).person_id == P
    _tight_caps(monkeypatch, sync_door_wait_seconds=0.1, max_concurrent_turns=1)
    caps = get_turn_caps()
    clearing = pause_call(monkeypatch, threads_delete_module, "_clear_absorbed_thread")
    erase = asyncio.ensure_future(ops.delete_conversation_person(P))
    await asyncio.wait_for(clearing.reached.wait(), WAIT_TIMEOUT_S)
    ran = asyncio.Event()

    async def _turn() -> None:
        caps.reserve_thread_slot(person_thread_id(Q))
        async with caps.run_reserved(person_thread_id(Q)):
            ran.set()

    turn = asyncio.ensure_future(_turn())

    def _turn_holds_the_lock() -> bool:
        lock = caps._thread_locks.get(person_thread_id(Q))
        return lock is not None and lock.locked()

    await poll_until(_turn_holds_the_lock)
    assert not ran.is_set()
    clearing.release()

    with pytest.raises(ThreadBusyError, match=re.escape(person_thread_id(Q))):
        await asyncio.wait_for(erase, WAIT_TIMEOUT_S)

    assert not await _exists(world, world.settings.keyspace.person_erasing_key(P))
    await asyncio.wait_for(turn, WAIT_TIMEOUT_S)
    assert ran.is_set()

    result = await ops.delete_conversation_person(P)

    assert (result["erased"], result["absorbed_person_ids"]) == (True, [Q])
    await assert_clean(
        world, P, Q, P1, P2, Q1, Q2, *p_ids, *q_ids, threads=person_threads(P, Q), parks=person_parks(P, Q)
    )
