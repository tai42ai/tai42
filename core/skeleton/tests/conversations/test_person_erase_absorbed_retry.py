"""A person erase over an absorbed person's route threads across a failed attempt and its retry.

The writer stamps an interrupted clearing leaves for its retry, writes that land around the
clearing, the turns in flight it refuses or leaves, and a chain of links; the persons run the real
script text on ``fakeredis[lua]``.
"""

from __future__ import annotations

import asyncio
import re

import pytest
from tai42_contract.errors import UnavailableError
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.conversations.caps import get_turn_caps
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.thread_ids import route_thread_id
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.conversations import threads_delete as threads_delete_module
from tai42_skeleton.operations.errors import ConflictError

from .conftest import (
    _channel_route,
    pause_call,
)
from .linked_erase import (
    I2,
    LINE,
    LINE_B,
    LINE_B_IDENTITY,
    LINE_I2,
    LINE_IDENTITY,
    M1,
    M2,
    P1,
    P2,
    Q1,
    Q2,
    R1,
    M,
    P,
    Q,
    R,
    answer_newest_turn,
    channel_address,
    complete_parked_turn,
    held_operator_send,
    leftovers,
    look_under_the_hold,
    person,
    q_chat_on_line,
    record_thread_reservations,
    scheduled,
    single_address_person,
    states_pg,
    thread_writers,
    two_address_person,
    world,
    writer_threads,
)

pytestmark = pytest.mark.usefixtures("door_context", world.__name__, states_pg.__name__)


def _state_clear_fails_once(monkeypatch) -> list[str]:
    """The thread state clear raises the retriable error on its first call; answers the calls."""
    real = threads_delete_module._erase_thread_state
    calls: list[str] = []

    async def _failing_once(route_names: list[str], thread_id: str, also_targets=()) -> int:
        calls.append(thread_id)
        if len(calls) == 1:
            raise UnavailableError("the pending saves are unsettled")
        return await real(route_names, thread_id, also_targets)

    monkeypatch.setattr(threads_delete_module, "_erase_thread_state", _failing_once)
    return calls


_STEPS = ("cancel_parks", "checkpoint", "memories", "drop_thread", "state_clear")


def _each_step_fails_once(monkeypatch, world, thread: str) -> list[str]:
    """Each clearing step of ``thread`` raises on one attempt, in turn; answers the steps that failed."""
    from tai42_skeleton.interactions import helper as interactions_helper

    failed: list[str] = []
    manager = world.lua_env.manager

    def _failing(step: str, owner, name: str, error: Exception, matches) -> None:
        real = getattr(owner, name)

        async def _call(*args, **kwargs):
            if matches(*args, **kwargs) and step not in failed and len(failed) == _STEPS.index(step):
                failed.append(step)
                raise error
            return await real(*args, **kwargs)

        monkeypatch.setattr(owner, name, _call)

    _failing(
        "cancel_parks",
        interactions_helper,
        "cancel_parks_for_thread",
        RuntimeError("the parks store is unreachable"),
        lambda thread_id, **_: thread_id == thread,
    )
    _failing(
        "checkpoint",
        threads_delete_module,
        "_delete_thread_checkpoint",
        RuntimeError("the checkpoint store is unreachable"),
        lambda thread_id: thread_id == thread,
    )
    _failing(
        "memories",
        threads_delete_module,
        "_delete_thread_memories",
        RuntimeError("the memory's store is unreachable"),
        lambda thread_id: thread_id == thread,
    )
    _failing(
        "drop_thread",
        manager.records,
        "drop_thread",
        RuntimeError("the records store is unreachable"),
        lambda route_name, thread_id: thread_id == thread,
    )
    _failing(
        "state_clear",
        threads_delete_module,
        "_erase_thread_state",
        UnavailableError("the pending saves are unsettled"),
        lambda route_names, thread_id, also_targets=(): thread_id == thread,
    )
    return failed


async def test_an_erase_stopped_after_a_thread_drop_is_finished_by_its_retry(world, monkeypatch):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    thread, chat = await q_chat_on_line(world)
    await world.park(f"{Q}-park", thread)
    world.thread_state(thread)
    assert (await world.link(Q, P)).person_id == P
    failed = _each_step_fails_once(monkeypatch, world, thread)

    for step in _STEPS:
        with pytest.raises((RuntimeError, UnavailableError)):
            await ops.delete_conversation_person(P)
        assert failed[-1] == step
        assert await world.redis.exists(world.settings.keyspace.person_erasing_key(P)) == 0
        assert thread in await writer_threads(world, Q)
        assert thread in (await world.persons.read_for_erase(P)).route_threads

    result = await ops.delete_conversation_person(P)

    assert result["erased"] is True
    assert result["absorbed_person_ids"] == [Q]
    assert result["removed"] == len(p_ids)
    assert await leftovers(world, P, Q, chat, threads=(thread,), parks=(f"{Q}-park",)) == {}


async def test_a_write_inside_the_clearing_is_cleared_with_the_thread(world, monkeypatch):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    thread, chat = await q_chat_on_line(world)
    world.thread_state(thread)
    assert (await world.link(Q, P)).person_id == P
    await world.seed(person(M, channel_address(LINE_I2, Q1)), state=False)
    dropping = pause_call(
        monkeypatch,
        world.lua_env.manager.records,
        "drop_thread",
        when=lambda route_name, thread_id: thread_id == thread,
    )
    erase = asyncio.ensure_future(ops.delete_conversation_person(P))
    await asyncio.wait_for(dropping.reached.wait(), WAIT_TIMEOUT_S)
    await world.lua_env.manager.put_route(LINE_I2)
    m_write = await world.record(f"{M}-in-1", LINE_I2, thread, Q1, our_identity=I2)
    assert await thread_writers(world, thread) == {Q, M}
    dropping.release()

    result = await asyncio.wait_for(erase, WAIT_TIMEOUT_S)

    assert result["erased"] is True
    assert result["removed"] == len(p_ids) + 2
    for message_id in (chat, m_write):
        assert await world.lua_env.store.get_record(message_id) is None
    assert thread in world.saver.deleted
    assert world.states_naming(thread) == []
    assert await thread_writers(world, thread) == set()
    assert await writer_threads(world, M) == {thread}


@pytest.mark.parametrize("continued_by", ["an_unlink", "an_unlink_then_a_link", "none"])
async def test_a_thread_continued_between_a_failed_attempt_and_its_retry_is_left(
    world,
    monkeypatch,
    continued_by,
):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    m_ids = await two_address_person(world, M, M1, M2, age_days=2)
    thread, q_ids = await single_address_person(world, Q, Q1)
    assert (await world.link(Q, P)).person_id == P
    _state_clear_fails_once(monkeypatch)
    with pytest.raises(UnavailableError):
        await ops.delete_conversation_person(P)
    assert (await thread_writers(world, thread), await writer_threads(world, Q)) == (set(), {thread})
    assert await world.redis.exists(world.settings.keyspace.person_erasing_key(P)) == 0
    forgotten_before = len(world.saver.deleted)

    if continued_by == "none":
        p_send = await held_operator_send(world, monkeypatch, LINE, Q1)
        assert await thread_writers(world, thread) == {P}

        result = await ops.delete_conversation_person(P)

        assert result["erased"] is True
        assert result["removed"] == len(p_ids) + 1
        assert await leftovers(world, P, Q, p_send, *q_ids, threads=(thread,), parks=(f"{Q}-park-thread",)) == {}
        return
    detached = await world.persons.detach(P, door="channel:twilio", our_identity=LINE_IDENTITY, address=Q1)
    n_id = detached.person_id
    n_write = await world.record(f"{n_id}-in-1", LINE, thread, Q1)
    assert await thread_writers(world, thread) == {n_id}
    if continued_by == "an_unlink_then_a_link":
        assert (await world.link(n_id, M)).person_id == M

    result = await ops.delete_conversation_person(P)

    assert result["erased"] is True
    assert result["removed"] == len(p_ids)
    assert (await world.lua_env.store.get_record(n_write)).thread_id == thread
    assert thread not in world.saver.deleted[forgotten_before:]
    assert await thread_writers(world, thread) == {n_id}
    if continued_by == "an_unlink":
        assert (await world.index())[world.index_field(channel_address(LINE, Q1))] == n_id
        return

    result = await ops.delete_conversation_person(M)

    assert result["erased"] is True
    assert result["removed"] == len(m_ids) + 1
    assert await world.lua_env.store.get_record(n_write) is None
    assert thread in world.saver.deleted[forgotten_before:]
    assert await leftovers(world, M, n_id, n_write, threads=(thread,)) == {}


_RELAY = _channel_route("relay", LINE_IDENTITY)


async def _q_on_two_routes(world) -> tuple[list[str], str, list[str], str, list[str]]:
    """Q's one address chats in ``bridge:line:{a}``; ``line`` moves to the identity i2, and Q's address
    then writes ``bridge:relay:{a}`` on a new route under the first identity. Answers P's ids, the
    first thread with Q's ids in it, and the relay thread with its ids."""
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    first, q_ids = await single_address_person(world, Q, Q1)
    await world.lua_env.manager.put_route(LINE_I2)
    await world.lua_env.manager.put_route(_RELAY)
    relay = route_thread_id(_RELAY.route_name, Q1)
    relay_ids = [await world.record(f"{Q}-in-r", _RELAY, relay, Q1)]
    await world.park(f"{Q}-park-r", relay)
    world.thread_state(relay)
    return p_ids, first, q_ids, relay, relay_ids


@pytest.mark.usefixtures(scheduled.__name__)
async def test_a_refusal_after_one_route_thread_was_cleared_keeps_that_clearing(
    world,
    monkeypatch,
    scheduled,
):
    _p_ids, first, q_ids, relay, relay_ids = await _q_on_two_routes(world)
    assert (await world.link(Q, P)).person_id == P
    assert (await world.persons.read_for_erase(P)).route_threads == [first, relay]
    reached = pause_call(
        monkeypatch,
        threads_delete_module,
        "_clear_route_thread",
        when=lambda _person, _erased, thread, _caps: thread == relay,
    )
    erase = asyncio.ensure_future(ops.delete_conversation_person(P))
    await asyncio.wait_for(reached.reached.wait(), WAIT_TIMEOUT_S)
    assert world.states_naming(first) == []
    await intake_module.accept(
        "twilio", LINE_IDENTITY, Q1, Q1, "hi", "PID-W2", medium_message_id="m-PID-W2", reply_to_medium_message_id=None
    )
    assert [intake.thread_id for intake in scheduled] == [relay]
    reached.release()

    with pytest.raises(ConflictError):
        await asyncio.wait_for(erase, WAIT_TIMEOUT_S)

    assert world.states_naming(first) == []
    assert await thread_writers(world, first) == set()
    assert first in await writer_threads(world, Q)
    assert world.states_naming(relay) != []
    assert await thread_writers(world, relay) == {Q, P}
    await answer_newest_turn(world, scheduled)

    result = await ops.delete_conversation_person(P)

    assert result["erased"] is True
    assert world.states_naming(relay) == []
    assert await leftovers(world, P, Q, *q_ids, *relay_ids, threads=(first, relay)) == {}


async def test_a_turns_state_in_a_thread_written_after_its_clearing_is_kept(world, monkeypatch):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    thread, q_ids = await single_address_person(world, Q, Q1)
    assert (await world.link(Q, P)).person_id == P
    final = pause_call(monkeypatch, threads_delete_module, "_erase_person_state")
    erase = asyncio.ensure_future(ops.delete_conversation_person(P))
    await asyncio.wait_for(final.reached.wait(), WAIT_TIMEOUT_S)
    assert world.states_naming(thread) == []
    assert await thread_writers(world, thread) == set()
    await world.lua_env.manager.put_route(LINE_I2)
    await world.seed(person(M, channel_address(LINE_I2, Q1)), state=False)
    m_write = await world.record(f"{M}-in-1", LINE_I2, thread, Q1, our_identity=I2)
    world.thread_state(thread)
    final.release()

    result = await asyncio.wait_for(erase, WAIT_TIMEOUT_S)

    assert result["erased"] is True
    assert result["removed"] == len(p_ids) + len(q_ids)
    assert world.states_naming(thread) != []
    assert (await world.lua_env.store.get_record(m_write)).thread_id == thread
    assert await thread_writers(world, thread) == {M}


async def test_a_thread_delete_stopped_by_its_drop_is_finished_by_its_retry(world, monkeypatch):
    await world.routes(LINE, LINE_B)
    thread, q_ids = await single_address_person(world, Q, Q1)
    records = world.lua_env.manager.records
    real_drop = records.drop_thread
    drops: list[str] = []

    async def _drop_fails_once(route_name: str, thread_id: str) -> int:
        drops.append(thread_id)
        if len(drops) == 1:
            raise RuntimeError("the records store is unreachable")
        return await real_drop(route_name, thread_id)

    monkeypatch.setattr(records, "drop_thread", _drop_fails_once)

    with pytest.raises(RuntimeError, match="the records store is unreachable"):
        await ops.delete_conversation_thread(LINE.route_name, thread)

    for message_id in q_ids:
        assert (await world.lua_env.store.get_record(message_id)).thread_id == thread
    assert await thread_writers(world, thread) == {Q}
    between = await world.record(f"{Q}-in-2", LINE, thread, Q1)

    result = await ops.delete_conversation_thread(LINE.route_name, thread)

    assert result["removed"] == len(q_ids) + 1
    assert await thread_writers(world, thread) == set()
    assert await writer_threads(world, Q) == {thread}
    after = await world.record(f"{Q}-in-3", LINE, thread, Q1)
    assert await thread_writers(world, thread) == {Q}
    assert [await world.lua_env.store.get_record(message_id) for message_id in (*q_ids, between)] == [None] * (
        len(q_ids) + 1
    )
    assert (await world.lua_env.store.get_record(after)).thread_id == thread


@pytest.mark.parametrize("cleared_by", ["thread_delete", "erase"])
async def test_a_write_after_the_drop_stays_recorded(world, monkeypatch, cleared_by):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    m_ids = await two_address_person(world, M, M1, M2, age_days=2)
    thread, _q_ids = await single_address_person(world, Q, Q1)
    dropped = pause_call(
        monkeypatch,
        world.lua_env.manager.records,
        "drop_thread",
        after=True,
        when=lambda route_name, thread_id: thread_id == thread,
    )
    if cleared_by == "thread_delete":
        clearing = asyncio.ensure_future(ops.delete_conversation_thread(LINE.route_name, thread))
        writer, route, our_identity, survivor = Q, LINE, LINE_IDENTITY, P
    else:
        assert (await world.link(Q, P)).person_id == P
        clearing = asyncio.ensure_future(ops.delete_conversation_person(P))
        writer, route, our_identity, survivor = R, LINE_I2, I2, M
    await asyncio.wait_for(dropped.reached.wait(), WAIT_TIMEOUT_S)
    if cleared_by == "erase":
        await world.lua_env.manager.put_route(LINE_I2)
        await world.seed(person(R, channel_address(LINE_I2, Q1)), state=False)
    late = await world.record(f"{writer}-late", route, thread, Q1, our_identity=our_identity)
    dropped.release()
    await asyncio.wait_for(clearing, WAIT_TIMEOUT_S)

    assert await thread_writers(world, thread) == {writer}
    assert await writer_threads(world, writer) == {thread}
    assert (await world.lua_env.store.get_record(late)).thread_id == thread
    assert (await world.link(writer, survivor)).person_id == survivor

    result = await ops.delete_conversation_person(survivor)

    assert result["erased"] is True
    assert result["removed"] == len(p_ids if survivor == P else m_ids) + 1
    assert await world.lua_env.store.get_record(late) is None


async def test_a_write_after_a_thread_deletes_drop_is_wiped_by_its_writers_own_erase(world, monkeypatch):
    await world.routes(LINE)
    thread, _q_ids = await single_address_person(world, Q, Q1)
    dropped = pause_call(
        monkeypatch,
        world.lua_env.manager.records,
        "drop_thread",
        after=True,
        when=lambda route_name, thread_id: thread_id == thread,
    )
    clearing = asyncio.ensure_future(ops.delete_conversation_thread(LINE.route_name, thread))
    await asyncio.wait_for(dropped.reached.wait(), WAIT_TIMEOUT_S)
    late = await world.record(f"{Q}-late", LINE, thread, Q1)
    dropped.release()
    await asyncio.wait_for(clearing, WAIT_TIMEOUT_S)
    assert await thread_writers(world, thread) == {Q}

    result = await ops.delete_conversation_person(Q)

    assert result["erased"] is True
    assert result["removed"] == 1
    assert await world.lua_env.store.get_record(late) is None
    assert await thread_writers(world, thread) == set()
    assert await writer_threads(world, Q) == set()


@pytest.mark.parametrize("work", ["held_send", "park_completion", "operator_send"])
async def test_the_absorbed_persons_own_work_after_the_link_is_wiped_with_its_thread(
    world,
    monkeypatch,
    work,
):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    thread, chat = await q_chat_on_line(world)
    held = await world.held_send(Q1) if work == "held_send" else None
    if work == "park_completion":
        await world.park(f"{Q}-park", thread)
    assert (await world.link(Q, P)).person_id == P

    if held is not None:
        await held.fail()
        landed = held.message_id
    elif work == "park_completion":
        landed = await complete_parked_turn(world, monkeypatch, thread, f"{Q}-done")
    else:
        landed = await held_operator_send(world, monkeypatch, LINE, Q1)
    assert (await world.lua_env.store.get_record(landed)).thread_id == thread

    assert await thread_writers(world, thread) == {Q, P}
    result = await ops.delete_conversation_person(P)

    assert result["erased"] is True
    assert result["removed"] == len(p_ids) + 2
    for message_id in (chat, landed):
        assert await world.lua_env.store.get_record(message_id) is None
    assert await leftovers(world, P, Q, chat, landed, threads=(thread,), parks=(f"{Q}-park",)) == {}


@pytest.mark.usefixtures(scheduled.__name__)
async def test_a_live_intake_in_a_continued_route_thread_is_no_409(world, scheduled):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    thread, chat = await q_chat_on_line(world)
    assert (await world.link(Q, P)).person_id == P
    detached = await world.persons.detach(P, door="channel:twilio", our_identity=LINE_IDENTITY, address=Q1)
    n_write = await world.record("n-in-1", LINE, thread, Q1)
    pending = await intake_module.accept(
        "twilio", LINE_IDENTITY, Q1, Q1, "hi", "PID-N2", medium_message_id="m-PID-N2", reply_to_medium_message_id=None
    )
    assert [intake.thread_id for intake in scheduled] == [thread]
    assert await world.lua_env.store.thread_has_live_intake(thread)

    result = await ops.delete_conversation_person(P)

    assert result["erased"] is True
    assert result["removed"] == len(p_ids)
    for message_id in (chat, n_write, pending):
        assert (await world.lua_env.store.get_record(message_id)).thread_id == thread
    assert await world.lua_env.store.thread_has_live_intake(thread)
    assert await thread_writers(world, thread) == {Q, detached.person_id}


@pytest.mark.usefixtures(scheduled.__name__)
async def test_a_live_intake_in_a_thread_continued_after_the_read_is_no_409(
    world,
    monkeypatch,
    scheduled,
):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    thread, chat = await q_chat_on_line(world)
    assert (await world.link(Q, P)).person_id == P
    await world.seed(person(R, channel_address(LINE_I2, Q1)), state=False)
    clearing = pause_call(
        monkeypatch,
        threads_delete_module,
        "_clear_route_thread",
        when=lambda _person, _erased, paused, _caps: paused == thread,
    )
    erase = asyncio.ensure_future(ops.delete_conversation_person(P))
    await asyncio.wait_for(clearing.reached.wait(), WAIT_TIMEOUT_S)
    await world.lua_env.manager.put_route(LINE_I2)
    pending = await intake_module.accept(
        "twilio", I2, Q1, Q1, "hi", "PID-R2", medium_message_id="m-PID-R2", reply_to_medium_message_id=None
    )
    assert [intake.thread_id for intake in scheduled] == [thread]
    assert await thread_writers(world, thread) == {Q, R}
    clearing.release()

    result = await asyncio.wait_for(erase, WAIT_TIMEOUT_S)

    assert result["erased"] is True
    assert result["removed"] == len(p_ids)
    for message_id in (chat, pending):
        assert (await world.lua_env.store.get_record(message_id)).thread_id == thread
    assert await thread_writers(world, thread) == {Q, R}


def _in_flight_message(thread: str) -> str:
    return f"conversation person '{P}' has a turn in flight in thread '{thread}'; retry once it drains"


@pytest.mark.usefixtures(scheduled.__name__)
async def test_a_live_intake_on_an_absorbed_route_thread_is_a_409_before_the_fifo(
    world,
    monkeypatch,
    scheduled,
):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    thread, chat = await q_chat_on_line(world)
    pending = await intake_module.accept(
        "twilio", LINE_IDENTITY, Q1, Q1, "hi", "PID-Q2", medium_message_id="m-PID-Q2", reply_to_medium_message_id=None
    )
    assert [intake.thread_id for intake in scheduled] == [thread]
    assert (await world.link(Q, P)).person_id == P
    reserved = record_thread_reservations(monkeypatch, get_turn_caps())

    with pytest.raises(ConflictError, match=re.escape(_in_flight_message(thread))):
        await ops.delete_conversation_person(P)

    assert reserved == []
    assert await world.redis.exists(world.settings.keyspace.person_erasing_key(P)) == 0
    await answer_newest_turn(world, scheduled)

    result = await ops.delete_conversation_person(P)

    assert result["erased"] is True
    assert result["removed"] == len(p_ids) + 2
    assert await leftovers(world, P, Q, chat, pending, threads=(thread,)) == {}


@pytest.mark.usefixtures(scheduled.__name__)
async def test_a_live_intake_after_the_early_check_is_a_409_before_the_hold(
    world,
    monkeypatch,
    scheduled,
):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    thread, chat = await q_chat_on_line(world)
    assert (await world.link(Q, P)).person_id == P
    clearing = pause_call(
        monkeypatch,
        threads_delete_module,
        "_clear_route_thread",
        when=lambda _person, _erased, paused, _caps: paused == thread,
    )
    erase = asyncio.ensure_future(ops.delete_conversation_person(P))
    await asyncio.wait_for(clearing.reached.wait(), WAIT_TIMEOUT_S)
    pending = await intake_module.accept(
        "twilio", LINE_IDENTITY, Q1, Q1, "hi", "PID-Q3", medium_message_id="m-PID-Q3", reply_to_medium_message_id=None
    )
    assert [intake.thread_id for intake in scheduled] == [thread]
    assert await thread_writers(world, thread) == {Q, P}
    clearing.release()

    with pytest.raises(ConflictError, match=re.escape(_in_flight_message(thread))):
        await asyncio.wait_for(erase, WAIT_TIMEOUT_S)

    assert await world.redis.exists(world.settings.keyspace.person_erasing_key(P)) == 0
    assert (await world.lua_env.store.get_record(chat)).thread_id == thread
    await answer_newest_turn(world, scheduled)

    result = await ops.delete_conversation_person(P)

    assert result["erased"] is True
    assert result["removed"] == len(p_ids) + 2
    assert await leftovers(world, P, Q, chat, pending, threads=(thread,)) == {}


@pytest.mark.usefixtures(scheduled.__name__)
async def test_a_live_intake_after_the_check_before_the_hold_is_the_409_under_it(
    world,
    monkeypatch,
    scheduled,
):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    thread, chat = await q_chat_on_line(world)
    assert (await world.link(Q, P)).person_id == P
    held = pause_call(monkeypatch, world.persons, "outside_writer", when=look_under_the_hold(thread))
    erase = asyncio.ensure_future(ops.delete_conversation_person(P))
    await asyncio.wait_for(held.reached.wait(), WAIT_TIMEOUT_S)
    pending = await intake_module.accept(
        "twilio", LINE_IDENTITY, Q1, Q1, "hi", "PID-Q9", medium_message_id="m-PID-Q9", reply_to_medium_message_id=None
    )
    assert [intake.thread_id for intake in scheduled] == [thread]
    held.release()

    with pytest.raises(ConflictError, match=re.escape(_in_flight_message(thread))):
        await asyncio.wait_for(erase, WAIT_TIMEOUT_S)

    assert await world.redis.exists(world.settings.keyspace.person_erasing_key(P)) == 0
    assert (await world.lua_env.store.get_record(chat)).thread_id == thread
    await answer_newest_turn(world, scheduled)

    result = await ops.delete_conversation_person(P)

    assert result["erased"] is True
    assert result["removed"] == len(p_ids) + 2
    assert await leftovers(world, P, Q, chat, pending, threads=(thread,)) == {}


@pytest.mark.usefixtures(scheduled.__name__)
async def test_a_send_in_the_erase_window_is_deleted_and_a_message_after_the_drop_stands(
    world,
    monkeypatch,
    scheduled,
    caplog,
):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=1)
    thread, chat = await q_chat_on_line(world)
    assert (await world.link(Q, P)).person_id == P

    def _is_thread(route_name, thread_id):
        return thread_id == thread

    before_drop = pause_call(monkeypatch, world.lua_env.manager.records, "drop_thread", when=_is_thread)
    after_drop = pause_call(monkeypatch, world.lua_env.manager.records, "drop_thread", after=True, when=_is_thread)
    erase = asyncio.ensure_future(ops.delete_conversation_person(P))
    await asyncio.wait_for(before_drop.reached.wait(), WAIT_TIMEOUT_S)
    held = await world.held_send(Q1)
    begun = await world.lua_env.store.get_record(held.message_id)
    assert (begun.thread_id, begun.delivery_status) == (thread, DeliveryStatus.SENDING)
    before_drop.release()
    await asyncio.wait_for(after_drop.reached.wait(), WAIT_TIMEOUT_S)
    await held.answer(Q1, LINE_IDENTITY)
    assert await world.lua_env.store.get_record(held.message_id) is None
    assert any(record.levelname == "WARNING" and held.message_id in record.getMessage() for record in caplog.records)
    fresh = await intake_module.accept(
        "twilio", LINE_IDENTITY, Q1, Q1, "hi", "PID-Q4", medium_message_id="m-PID-Q4", reply_to_medium_message_id=None
    )
    assert [intake.thread_id for intake in scheduled] == [thread]
    after_drop.release()

    result = await asyncio.wait_for(erase, WAIT_TIMEOUT_S)

    assert result["erased"] is True
    assert result["removed"] == len(p_ids) + 1
    assert await world.lua_env.store.get_record(chat) is None
    page, _unreadable = await world.lua_env.store.list_thread_records(LINE.route_name, thread, limit=50)
    assert [record.message_id for record in page.records] == [fresh]


async def test_a_chain_of_links_is_erased_whole_and_names_its_last_survivor(world):
    await world.routes(LINE, LINE_B)
    p_ids = await two_address_person(world, P, P1, P2, age_days=2)
    q_ids = await two_address_person(world, Q, Q1, Q2, age_days=1)
    r_thread, r_ids = await single_address_person(world, R, R1)
    assert (await world.link(R, Q)).person_id == Q
    assert (await world.link(Q, P)).person_id == P

    for absorbed_id in (Q, R):
        assert await world.redis.get(world.settings.keyspace.person_absorbed_into_key(absorbed_id)) == P
        with pytest.raises(ConflictError, match=re.escape(f"absorbed into person '{P}'")):
            await ops.delete_conversation_person(absorbed_id)
    assert await world.redis.smembers(world.settings.keyspace.person_absorbed_key(P)) == {Q, R}
    assert r_thread in (await world.persons.read_for_erase(P)).route_threads

    result = await ops.delete_conversation_person(P)

    assert result["erased"] is True
    assert result["absorbed_person_ids"] == [Q, R]
    assert result["removed"] == len(p_ids) + len(q_ids) + len(r_ids)
    assert r_thread in world.saver.deleted
    assert world.states_naming(r_thread) == []
    assert (
        await leftovers(world, P, Q, R, *p_ids, *q_ids, *r_ids, threads=(r_thread,), parks=(f"{R}-park-thread",)) == {}
    )
    assert await world.redis.exists(world.settings.keyspace.person_absorbed_key(P)) == 0


async def test_an_absorbed_persons_thread_is_dropped_on_a_route_its_address_left_afterwards(world):
    await world.routes(LINE, LINE_B)
    await world.seed(person(P, channel_address(LINE, P1), age_days=2))
    q_ids = await two_address_person(world, Q, Q1, Q2, age_days=1)
    assert (await world.link(Q, P)).person_id == P
    await world.persons.detach(P, door="channel:twilio", our_identity=LINE_B_IDENTITY, address=Q2)
    q_on_b = [
        message_id
        for message_id in q_ids
        if (await world.lua_env.store.get_record(message_id)).route_name == LINE_B.route_name
    ]
    assert q_on_b
    assert LINE_B.route_name in (await world.persons.read_for_erase(P)).thread_routes[Q]
    assert {route for address in (await world.persons.get_by_id(P)).addresses for route in address.routes} == {
        LINE.route_name
    }

    result = await ops.delete_conversation_person(P)

    assert result["erased"] is True
    assert result["removed"] == len(q_ids)
    for message_id in q_ids:
        assert await world.lua_env.store.get_record(message_id) is None
