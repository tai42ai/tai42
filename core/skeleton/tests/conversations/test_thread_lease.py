"""The cross-worker per-thread turn mutex (:mod:`tai42_skeleton.conversations.thread_lease`).

Two ``TurnCaps`` instances sharing one fake Redis stand in for two workers: their per-worker
FIFOs are independent, so the ONLY thing serializing a turn on the same thread across them is
the Redis lease. The fake ages a lease's TTL through its ``advance`` time-travel, and the
lease module's ``asyncio.sleep`` is replaced by a controllable clock so the heartbeat steps
deterministically. A waiting worker wakes on the release the holder publishes.
"""

from __future__ import annotations

import asyncio as _aio
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from itertools import count
from typing import Any

import pytest
from fakeredis import FakeServer, aioredis
from tai42_contract.conversations import ChannelConversationRoute, ConversationRoute
from tai42_kit.clients.impl.redis import KitAsyncPubSub
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.settings import UnknownOwnedSettingError
from tai42_kit.time_testing import (
    WAIT_TIMEOUT_S,
    in_virtual_time,
    park_until,
    park_until_first_done,
    poll_until,
    poll_until_blocking,
    wait_reached,
)

from tai42_skeleton.conversations import cache as cache_module
from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import persons as persons_module
from tai42_skeleton.conversations import target_config as target_config_module
from tai42_skeleton.conversations.caps import TurnCaps
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.thread_ids import PERSON_THREAD_PREFIX
from tai42_skeleton.conversations.thread_lease import ThreadLeaseLostError, ThreadTurnLease
from tai42_skeleton.conversations.turn.operator_send import operator_send
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.settings.owned_settings import require_known_owned_settings
from tai42_skeleton.utils import redis_lease as redis_lease_module
from tai42_skeleton.utils.redis_lease import LeaseWaitExpiredError

from .._fakes.conversation_operations import serve_operations_manager
from .._fakes.kit_redis import KitFakeRedis
from .conftest import (
    DeclaresNoRunKind,
    FakeManager,
    _tool_api_route,
    durable_manager,
    fixed_settings,
    hold_thread_turn,
    serve_record_store_client,
    serve_tool,
)
from .fake_record_redis import FakeRecordRedis

_THREAD = "bridge:line:+15550002222"


class _NoLease:
    """A lease disabled to no-op, used to show the lost update the mutex prevents."""

    @asynccontextmanager
    async def held(self, thread_id: str) -> AsyncIterator[None]:
        yield


class _ShimAsyncio:
    """The lease module's ``asyncio``, with ``sleep`` routed to a test clock and every other
    name delegated to the real module."""

    def __init__(self, sleep) -> None:
        self.sleep = sleep

    def __getattr__(self, name: str):
        return getattr(_aio, name)


class _Clock:
    """The lease module's clock: each heartbeat tick is granted one at a time so a test can
    interleave TTL time-travel between refreshes; any other sleep yields once."""

    def __init__(self, refresh_seconds: float) -> None:
        self._refresh = refresh_seconds
        self._beats: _aio.Queue[None] = _aio.Queue()
        # Set while the heartbeat waits for its next tick; cleared as it takes one.
        self.heartbeat_asleep = _aio.Event()

    async def sleep(self, delay: float) -> None:
        if delay == self._refresh:
            self.heartbeat_asleep.set()
            await self._beats.get()
        else:
            await _aio.sleep(0)

    async def beat(self) -> None:
        """Hand the heartbeat waiting for its tick exactly one; the caller awaits the refresh's outcome."""
        await wait_reached(self.heartbeat_asleep, "the heartbeat asleep for its refresh")
        self.heartbeat_asleep.clear()
        self._beats.put_nowait(None)

    async def refreshed(self) -> None:
        """One :meth:`beat`, returned once the heartbeat waits for its next tick again: the refresh ran."""
        await self.beat()
        await wait_reached(self.heartbeat_asleep, "the heartbeat asleep for its refresh")


class _FakeMonotonic:
    """The lease module's ``monotonic``, driven by the test so the heartbeat's lost-hold
    deadline is crossed on command rather than by wall-clock time."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _wire(monkeypatch, fake: FakeRecordRedis) -> None:
    ctx = client_ctx_yielding(fake)
    serve_record_store_client(monkeypatch, ctx)
    monkeypatch.setattr(target_config_module, "client_ctx", ctx)
    monkeypatch.setattr(redis_lease_module, "client_ctx", ctx)
    monkeypatch.setattr(persons_module, "client_ctx", ctx)


@pytest.fixture
def fake(monkeypatch) -> FakeRecordRedis:
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    caps_module._CAPS_CACHE.clear()
    f = FakeRecordRedis()
    _wire(monkeypatch, f)
    return f


async def _worker(
    caps: TurnCaps,
    worker_id: str,
    memory: dict[str, list[str]],
    spans: list[tuple[str, int, int]],
    order,
    hold: _aio.Event,
    entered: _aio.Event,
    thread_id: str = _THREAD,
) -> None:
    """One worker's turn: forks the thread's shared memory (read parent, append child, write
    back), pausing on ``hold`` so a sibling worker's turn overlaps it if nothing serializes
    them. Records its start/end so a test can assert the spans do not overlap."""
    caps.reserve_thread_slot(thread_id)
    async with caps.run_reserved(thread_id):
        start = next(order)
        entered.set()
        parent = list(memory["messages"])
        await park_until(hold)
        parent.append(worker_id)
        memory["messages"] = parent
        spans.append((worker_id, start, next(order)))


@in_virtual_time
async def test_headline_two_workers_serialize_and_keep_both_turns(fake):
    # Two workers, one thread: the lease serializes their turns, so the second reads the
    # first's write and the thread memory keeps BOTH turns' messages.
    source = fixed_settings(ConversationsSettings())
    worker_a, worker_b = TurnCaps(source), TurnCaps(source)
    memory: dict[str, list[str]] = {"messages": []}
    spans: list[tuple[str, int, int]] = []
    order = count()
    hold = _aio.Event()
    a_in, b_in = _aio.Event(), _aio.Event()

    ta = _aio.create_task(_worker(worker_a, "A", memory, spans, order, hold, a_in))
    tb = _aio.create_task(_worker(worker_b, "B", memory, spans, order, hold, b_in))
    await _aio.wait_for(a_in.wait(), WAIT_TIMEOUT_S)
    # A holds the lease; B is waiting for its release and cannot enter — its turn has not started.
    await _aio.sleep(0.1)
    assert not b_in.is_set()

    hold.set()
    await _aio.wait_for(_aio.gather(ta, tb), WAIT_TIMEOUT_S)

    # b. both turns' messages survived — the lost update the bug produces did not happen.
    assert memory["messages"] == ["A", "B"]
    # a. the spans do not overlap: A's turn ends before B's begins.
    span_a = next(s for s in spans if s[0] == "A")
    span_b = next(s for s in spans if s[0] == "B")
    assert span_a[2] <= span_b[1]


async def test_headline_without_the_lease_loses_an_update(fake):
    # The red half: with the lease disabled, both workers fork the SAME empty parent and the
    # last write wins, dropping one turn's message.
    source = fixed_settings(ConversationsSettings())
    worker_a, worker_b = TurnCaps(source), TurnCaps(source)
    worker_a._lease, worker_b._lease = _NoLease(), _NoLease()  # pyright: ignore[reportAttributeAccessIssue]
    memory: dict[str, list[str]] = {"messages": []}
    spans: list[tuple[str, int, int]] = []
    order = count()
    hold = _aio.Event()
    a_in, b_in = _aio.Event(), _aio.Event()

    ta = _aio.create_task(_worker(worker_a, "A", memory, spans, order, hold, a_in))
    tb = _aio.create_task(_worker(worker_b, "B", memory, spans, order, hold, b_in))
    await wait_reached(a_in, "worker A's hold")
    await wait_reached(b_in, "worker B's hold")
    # Both turns entered concurrently and read the same empty parent.
    hold.set()
    await _aio.wait_for(_aio.gather(ta, tb), WAIT_TIMEOUT_S)

    # One update was lost: only a single turn's message survives.
    assert len(memory["messages"]) == 1


async def test_interrupt_spanning_turn_holds_the_lease_across_its_heartbeats(fake, monkeypatch):
    # A turn paused far longer than one lease stays exclusive because its heartbeat keeps
    # refreshing the lease; a sibling worker never acquires until it releases.
    monkeypatch.setenv("CONVERSATIONS_THREAD_LEASE_SECONDS", "2")
    monkeypatch.setenv("CONVERSATIONS_THREAD_LEASE_REFRESH_SECONDS", "1")
    clock = _Clock(refresh_seconds=1)
    monkeypatch.setattr(redis_lease_module, "asyncio", _ShimAsyncio(clock.sleep))

    source = fixed_settings(ConversationsSettings())
    worker_a, worker_b = TurnCaps(source), TurnCaps(source)
    memory: dict[str, list[str]] = {"messages": []}
    spans: list[tuple[str, int, int]] = []
    order = count()
    hold = _aio.Event()
    a_in, b_in = _aio.Event(), _aio.Event()

    ta = _aio.create_task(_worker(worker_a, "A", memory, spans, order, hold, a_in))
    tb = _aio.create_task(_worker(worker_b, "B", memory, spans, order, hold, b_in))
    await wait_reached(a_in, "worker A's hold")

    # Age the lease most of the way to expiry, then let the heartbeat refresh it — three times
    # over, well past one lease. After each refresh a sibling's attempt finds one full lease left.
    key = source().keyspace.thread_lease_key(_THREAD)
    for _ in range(3):
        fake.advance(1.2)
        await clock.refreshed()
        assert await worker_b._lease._lease._try_acquire(_hold_of(worker_b._lease, key, "sibling")) == 2000
        assert not b_in.is_set()

    hold.set()
    await _aio.wait_for(_aio.gather(ta, tb), WAIT_TIMEOUT_S)
    assert b_in.is_set()
    assert memory["messages"] == ["A", "B"]


async def test_crash_steal_lost_lease_cancels_the_turn(fake, monkeypatch):
    # A holder whose heartbeat has stopped loses the lease on TTL expiry; a second worker
    # adopts it and completes, and the stale holder's next refresh reports the loss, cancelling
    # its turn with ThreadLeaseLostError — one error outcome, no fork.
    monkeypatch.setenv("CONVERSATIONS_THREAD_LEASE_SECONDS", "2")
    monkeypatch.setenv("CONVERSATIONS_THREAD_LEASE_REFRESH_SECONDS", "1")
    clock = _Clock(refresh_seconds=1)
    monkeypatch.setattr(redis_lease_module, "asyncio", _ShimAsyncio(clock.sleep))

    source = fixed_settings(ConversationsSettings())
    worker_a, worker_b = TurnCaps(source), TurnCaps(source)
    memory: dict[str, list[str]] = {"messages": []}
    a_in = _aio.Event()

    ta = _aio.create_task(_stall_until_the_lease_is_lost(worker_a, memory, a_in))
    await wait_reached(a_in, "worker A's hold")

    # A's heartbeat is never granted a tick (crashed); its lease lapses.
    fake.advance(2.0)

    # A second worker adopts the free lease and completes.
    hold_b = _aio.Event()
    hold_b.set()
    tb = _aio.create_task(_worker(worker_b, "B", memory, [], count(), hold_b, _aio.Event()))
    await _aio.wait_for(tb, WAIT_TIMEOUT_S)
    assert memory["messages"] == ["B"]

    # A's next refresh sees the lease is no longer its own and cancels the turn.
    await clock.beat()
    with pytest.raises(ThreadLeaseLostError):
        await _aio.wait_for(ta, WAIT_TIMEOUT_S)
    # Exactly one outcome: B's write, never A's.
    assert memory["messages"] == ["B"]


async def test_partition_holder_self_cancels_once_the_lease_can_no_longer_be_proven(fake, monkeypatch):
    # A Redis partition: the holder's every heartbeat raises, so it never learns the lease is
    # gone from a returned-0. Without a deadline it retries forever against a lease that has
    # already lapsed server-side and been adopted — the exact cross-worker fork the mutex
    # exists to prevent. With the deadline it STOPS once monotonic time passes
    # thread_lease_seconds from its last proven refresh, self-cancelling with
    # ThreadLeaseLostError.
    monkeypatch.setenv("CONVERSATIONS_THREAD_LEASE_SECONDS", "2")
    monkeypatch.setenv("CONVERSATIONS_THREAD_LEASE_REFRESH_SECONDS", "1")
    clock = _Clock(refresh_seconds=1)
    monkeypatch.setattr(redis_lease_module, "asyncio", _ShimAsyncio(clock.sleep))
    mono = _FakeMonotonic()
    monkeypatch.setattr(redis_lease_module, "monotonic", mono)

    # Every lease refresh raises (the partition); acquire and release still reach the
    # fake, so a peer can adopt the lapsed lease.
    real_eval = fake.eval

    async def _partitioned_eval(script, numkeys, *keys_and_args):
        if "redis_lease:refresh" in script:
            raise ConnectionError("simulated redis partition")
        return await real_eval(script, numkeys, *keys_and_args)

    monkeypatch.setattr(fake, "eval", _partitioned_eval)

    source = fixed_settings(ConversationsSettings())
    worker_a, worker_b = TurnCaps(source), TurnCaps(source)
    memory: dict[str, list[str]] = {"messages": []}
    a_in = _aio.Event()

    ta = _aio.create_task(_stall_until_the_lease_is_lost(worker_a, memory, a_in))
    await wait_reached(a_in, "worker A's hold")

    # One second in: the refresh raises, but the lease is still under its full TTL, so the
    # holder logs and retries — it does NOT self-cancel.
    mono.advance(1.0)
    await clock.refreshed()
    assert not ta.done()

    # The lease's TTL lapses and a second worker adopts the free key via SET NX and completes.
    fake.advance(2.0)
    hold_b = _aio.Event()
    hold_b.set()
    tb = _aio.create_task(_worker(worker_b, "B", memory, [], count(), hold_b, _aio.Event()))
    await _aio.wait_for(tb, WAIT_TIMEOUT_S)
    assert memory["messages"] == ["B"]

    # The next heartbeat crosses thread_lease_seconds since the last proven refresh: the hold
    # can no longer be proven, so the holder self-cancels with ThreadLeaseLostError.
    mono.advance(1.0)
    await clock.beat()
    with pytest.raises(ThreadLeaseLostError):
        await _aio.wait_for(ta, WAIT_TIMEOUT_S)
    # Exactly one outcome: B's write, never A's.
    assert memory["messages"] == ["B"]


async def test_external_cancel_during_cleanup_is_not_swallowed(fake, monkeypatch):
    # A genuine shutdown cancel that lands while ``held`` is releasing must propagate, not be
    # absorbed by the cleanup — otherwise the turn would finish normally in the face of a real
    # cancellation.
    lease = ThreadTurnLease(fixed_settings(ConversationsSettings()))
    releasing, release_gate = _aio.Event(), _aio.Event()
    real_eval = fake.eval

    async def _slow_release(script, numkeys, *keys_and_args):
        if "redis_lease:release" in script:
            releasing.set()
            await park_until(release_gate)
        return await real_eval(script, numkeys, *keys_and_args)

    monkeypatch.setattr(fake, "eval", _slow_release)

    async def _finishes_normally() -> None:
        async with lease.held(_THREAD):
            pass

    task = _aio.create_task(_finishes_normally())
    await wait_reached(releasing, "the release")
    task.cancel()
    with pytest.raises(_aio.CancelledError):
        await _aio.wait_for(task, WAIT_TIMEOUT_S)
    release_gate.set()


def _hold_of(lease: ThreadTurnLease, key: str, token: str) -> redis_lease_module._Hold:
    """A hold of ``key`` by the running task under ``token``."""
    owner = _aio.current_task()
    assert owner is not None
    hold = redis_lease_module._Hold(key, _THREAD, owner, lease._lease_settings, "thread")
    hold.token = token
    return hold


async def test_release_is_token_guarded(fake):
    # A stale holder's release never deletes the lease a later holder adopted; only the token
    # that owns the lease can delete it.
    settings = ConversationsSettings()
    lease = ThreadTurnLease(lambda: settings)
    key = settings.keyspace.thread_lease_key(_THREAD)
    await fake.set(key, "adopter", px=2000, nx=True)

    await lease._lease._release(_hold_of(lease, key, "stale"))
    assert fake._strings.get(key) == "adopter"

    await lease._lease._release(_hold_of(lease, key, "adopter"))
    assert key not in fake._strings


# -- door coverage ------------------------------------------------------------------------
#
# Worker A holds the lease on a SEPARATE TurnCaps instance, so the door's own worker (the
# singleton) shares no per-worker lock with it — the only thing that can block the door is the
# cross-worker lease. Each door reaches the lease through ``run_reserved``.


async def _stall_until_the_lease_is_lost(worker: TurnCaps, memory: dict[str, list[str]], entered: _aio.Event) -> None:
    """Worker A's turn that never finishes its body: it leaves only by the lost-lease cancel."""
    worker.reserve_thread_slot(_THREAD)
    async with worker.run_reserved(_THREAD):
        entered.set()
        await _aio.Event().wait()
        memory["messages"].append("A")


def _lapse_at_the_wait_end(client, key: str, waits: list[float]):
    """A release wait whose holder never releases: it runs its full length, recorded in ``waits``,
    and the lease lapses at its end."""

    async def _lapse(woken: _aio.Event, seconds: float) -> None:
        waits.append(seconds)
        await client.delete(key)

    return _lapse


@asynccontextmanager
async def _lease_held_by_a(thread_id: str):
    """A separate worker holds ``thread_id``'s lease for the block's duration."""
    worker_a = TurnCaps(fixed_settings(ConversationsSettings()))
    holding, release = _aio.Event(), _aio.Event()

    task = _aio.create_task(hold_thread_turn(worker_a, thread_id, holding, release))
    await wait_reached(holding, "worker A's hold")
    caps_module._CAPS_CACHE.clear()  # the door builds a fresh singleton, distinct from worker A
    try:
        yield release
    finally:
        release.set()
        await task


@in_virtual_time
async def test_door_operator_send_blocks_behind_a_turn(fake, monkeypatch, delivery_spawns_closed):
    route = ChannelConversationRoute(
        owner="svc",
        route_name="line",
        door="channel:twilio",
        target_kind="agent",  # pyright: ignore[reportArgumentType]
        target_name="echo",
        runs_as="svc",
        our_identity="+15550001111",
        runs_as_fingerprint="fp-1",
    )
    manager = FakeManager(route)
    monkeypatch.setattr(cache_module, "get_conversations_manager", lambda: manager)
    fake.seed_route(route.route_name)
    async with _lease_held_by_a(_THREAD):
        send = _aio.create_task(
            operator_send(
                route=route,
                thread_id=_THREAD,
                client_address="+15550002222",
                text="on it",
                operator_principal="op-1",
            )
        )
        await _aio.sleep(0.1)
        assert not send.done()  # blocked on the cross-worker lease, not on any local lock

    record = await manager.records.get_record(await _aio.wait_for(send, WAIT_TIMEOUT_S))
    assert record is not None
    assert record.answer == "on it"


@in_virtual_time
async def test_door_delete_thread_blocks_behind_a_turn(fake, monkeypatch, checkpoint_saver):
    manager = durable_manager()
    serve_operations_manager(monkeypatch, lambda: manager)

    async def tool_route(route_name: str) -> ConversationRoute:
        return _tool_api_route(route_name)

    monkeypatch.setattr(manager, "get_route", tool_route)
    # The teardown asks the route's tool for its run kind; the process's real registry answers it on a
    # thread, a wait the virtual clock cannot fast-forward.
    serve_tool(monkeypatch, DeclaresNoRunKind())
    thread_id = "bridge:chat:+15550001111"

    async with _lease_held_by_a(thread_id):
        delete = _aio.create_task(ops.delete_conversation_thread("chat", thread_id))
        await _aio.sleep(0.1)
        assert not delete.done()
        assert checkpoint_saver.deleted == []  # nothing torn down while it waits on the lease

    result = await _aio.wait_for(delete, WAIT_TIMEOUT_S)
    assert result == {"removed": 0, "route_name": "chat", "thread_id": thread_id, "states_erased": 0}
    assert checkpoint_saver.deleted == [thread_id]


@in_virtual_time
async def test_door_person_gone_branch_serializes_behind_a_turn(fake, monkeypatch, checkpoint_saver):
    # No person row is seeded: the erase takes its person-gone branch.
    manager = durable_manager()
    serve_operations_manager(monkeypatch, lambda: manager)
    thread_id = f"{PERSON_THREAD_PREFIX}PID1"

    async with _lease_held_by_a(thread_id):
        delete = _aio.create_task(ops.delete_conversation_person("PID1"))
        await _aio.sleep(0.1)
        assert not delete.done()  # the person-gone checkpoint delete waits under the lease too
        assert checkpoint_saver.deleted == []

    result = await _aio.wait_for(delete, WAIT_TIMEOUT_S)
    assert result == {"person_id": "PID1", "removed": 0, "erased": False, "states_erased": 0, "absorbed_person_ids": []}
    assert checkpoint_saver.deleted == [thread_id]


# -- the lease handed over by notification ------------------------------------------------
#
# These cases run the REAL Lua and the REAL pub/sub of ``fakeredis``: the release script
# publishes the thread id on the release channel, and a waiting turn's listener wakes it.


class _LuaRedis(aioredis.FakeRedis):
    """A Lua-executing fake that records every command it is sent."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.commands: list[tuple[str, ...]] = []
        # The steps of the lease ("acquire", "refresh", "release") that get no answer.
        self.unanswered: set[str] = set()
        # Set by a test to make a cut command's connection fail as it closes.
        self.fail_cut_close = False

    async def execute_command(self, *args: Any, **options: Any) -> Any:
        command = tuple(str(arg) for arg in args)
        self.commands.append(command)
        if any(f"redis_lease:{step}" in " ".join(command) for step in self.unanswered):
            try:
                await _aio.Event().wait()
            except _aio.CancelledError:
                if self.fail_cut_close:
                    raise ConnectionError("simulated failing close") from None
                raise
        return await super().execute_command(*args, **options)

    def attempts(self, step: str) -> int:
        return sum(1 for command in self.commands if f"redis_lease:{step}" in " ".join(command))

    def acquire_attempts(self) -> int:
        return self.attempts("acquire")


class _LuaServer:
    """One fake Redis server: the pooled command client and the dedicated listener connections."""

    def __init__(self) -> None:
        self.server = FakeServer()
        self.client = _LuaRedis(server=self.server, decode_responses=True)
        self.fresh_opened = 0
        self.fresh_settings: list[dict[str, Any]] = []
        # Set by a test to drop the listener's subscription: its pending read raises once.
        self.lose_subscription = _aio.Event()
        # The listener subscriptions currently open (subscribed and not yet closed).
        self.open_subscriptions = 0
        # Set by a test to make the next subscribe fail.
        self.refuse_subscribe = False
        # Set by a test to leave a subscribe without its confirmation.
        self.unconfirmed_subscribe = False
        # Set by a test to make closing a subscription fail.
        self.fail_close = False
        # Set by a test to drop the listener's connection under its pending read; the read
        # then waits for ``reconnect_gap`` and reconnects inside the same call, raising nothing.
        self.drop_under_read = _aio.Event()
        self.dropped = _aio.Event()
        self.reconnect_gap = _aio.Event()

    def client_ctx(self):
        server = self

        @asynccontextmanager
        async def _ctx(client_cls, settings=None, *, fresh=False, **kwargs):
            if not fresh:
                yield server.client
                return
            server.fresh_opened += 1
            options = settings.client_kwargs() if settings is not None else kwargs
            server.fresh_settings.append(options)
            conn = _ListenerRedis(server, server=server.server, decode_responses=options["decode_responses"])
            try:
                yield conn
            finally:
                await conn.aclose()

        return _ctx


class _FailingPubSub(KitAsyncPubSub):
    """A pub/sub whose pending listening read raises once the test sets ``lose_subscription``,
    or reconnects inside the read once it sets ``drop_under_read``."""

    def __init__(self, owner: _LuaServer, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._owner = owner
        self._open = False

    async def subscribe(self, *args: Any, **kwargs: Any) -> None:
        if self._owner.refuse_subscribe:
            self._owner.refuse_subscribe = False
            raise ConnectionError("subscribe refused")
        await super().subscribe(*args, **kwargs)
        self._open = True
        self._owner.open_subscriptions += 1

    async def aclose(self) -> None:
        if self._open:
            self._open = False
            self._owner.open_subscriptions -= 1
        await super().aclose()
        if self._owner.fail_close:
            raise ConnectionError("simulated failing close")

    async def get_message(self, ignore_subscribe_messages: bool = False, timeout: float | None = 0.0):
        if not ignore_subscribe_messages:
            if self._owner.unconfirmed_subscribe:
                await _aio.Event().wait()
            return await super().get_message(ignore_subscribe_messages, timeout)
        read = _aio.ensure_future(super().get_message(ignore_subscribe_messages, timeout))
        trip = _aio.ensure_future(park_until(self._owner.lose_subscription))
        drop = _aio.ensure_future(park_until(self._owner.drop_under_read))
        try:
            done = await park_until_first_done({read, trip, drop})
        finally:
            for pending in (read, trip, drop):
                if not pending.done():
                    pending.cancel()
        if read in done:
            return read.result()
        if trip in done:
            self._owner.lose_subscription.clear()
            raise ConnectionError("simulated lost subscription")
        self._owner.drop_under_read.clear()
        connection = self.connection
        assert connection is not None
        await connection.disconnect()
        self._owner.dropped.set()
        await park_until(self._owner.reconnect_gap)
        # The next read finds the connection closed and reconnects it, running the
        # connection's connect callbacks (the re-subscribe, then ``on_reconnect``).
        return await super().get_message(ignore_subscribe_messages, timeout=0.0)


class _ListenerRedis(KitFakeRedis):
    def __init__(self, owner: _LuaServer, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._owner = owner

    def pubsub(self, *, on_reconnect: Any = None, **kwargs: Any) -> KitAsyncPubSub:
        return _FailingPubSub(self._owner, self.connection_pool, on_reconnect=on_reconnect, **kwargs)


@pytest.fixture
def lua(monkeypatch) -> _LuaServer:
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    server = _LuaServer()
    monkeypatch.setattr(redis_lease_module, "client_ctx", server.client_ctx())
    return server


async def _hold(lease: ThreadTurnLease, thread_id: str, entered: _aio.Event, release: _aio.Event) -> None:
    """Hold ``thread_id``'s lease until ``release`` is set."""
    async with lease.held(thread_id):
        entered.set()
        await park_until(release)


async def _wait_and_take(lease: ThreadTurnLease, thread_id: str, waiting: _aio.Event) -> None:
    """Take ``thread_id``'s lease once free."""
    waiting.set()
    async with lease.held(thread_id):
        pass


def _record_release_waits(monkeypatch) -> list[str]:
    """Record each of the lease's release waits: ``"waiting"``, then how it ended, ``"woken"`` or ``"lease bound"``.

    A wait ends either on the listener's wake-up or when the holder's remaining lease runs out.
    """
    waits: list[str] = []
    real_wait = redis_lease_module._wait_for_release

    async def _recording(woken: _aio.Event, seconds: float) -> None:
        index = len(waits)
        waits.append("waiting")
        await real_wait(woken, seconds)
        waits[index] = "woken" if woken.is_set() else "lease bound"

    monkeypatch.setattr(redis_lease_module, "_wait_for_release", _recording)
    return waits


@in_virtual_time
async def test_a_waiter_takes_the_lease_within_one_listener_round_of_the_release(lua, monkeypatch):
    settings = ConversationsSettings()
    waits = _record_release_waits(monkeypatch)
    worker_a, worker_b = ThreadTurnLease(lambda: settings), ThreadTurnLease(lambda: settings)
    a_in, a_release, b_waiting = _aio.Event(), _aio.Event(), _aio.Event()
    holder = _aio.create_task(_hold(worker_a, _THREAD, a_in, a_release))
    await _aio.wait_for(a_in.wait(), WAIT_TIMEOUT_S)
    lua.client.commands.clear()

    waiter = _aio.create_task(_wait_and_take(worker_b, _THREAD, b_waiting))
    await _aio.wait_for(b_waiting.wait(), WAIT_TIMEOUT_S)
    await poll_until(lambda: waits == ["waiting"])
    await _aio.sleep(0.6)  # still waiting while A holds
    assert not waiter.done()

    a_release.set()
    await holder
    await _aio.wait_for(waiter, WAIT_TIMEOUT_S)
    # The one wait ended on the release's wake-up, not on A's remaining lease.
    assert waits == ["woken"]
    # One attempt before the listener, one after it subscribed, one after the release.
    assert lua.client.acquire_attempts() == 3


async def test_a_listener_without_decoded_responses_wakes_the_waiter(lua, monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_DECODE_RESPONSES", "false")
    settings = ConversationsSettings()
    waits = _record_release_waits(monkeypatch)
    worker_a, worker_b = ThreadTurnLease(lambda: settings), ThreadTurnLease(lambda: settings)
    a_in, a_release, b_waiting = _aio.Event(), _aio.Event(), _aio.Event()
    holder = _aio.create_task(_hold(worker_a, _THREAD, a_in, a_release))
    await wait_reached(a_in, "worker A's hold")
    waiter = _aio.create_task(_wait_and_take(worker_b, _THREAD, b_waiting))
    await wait_reached(b_waiting, "worker B waiting")
    await poll_until(lambda: waits == ["waiting"])
    a_release.set()
    await holder
    await _aio.wait_for(waiter, WAIT_TIMEOUT_S)
    assert lua.fresh_settings[0]["decode_responses"] is False
    assert waits == ["woken"]


async def test_an_uncontended_turn_takes_the_lease_without_a_listener(lua):
    settings = ConversationsSettings()
    lease = ThreadTurnLease(lambda: settings)
    async with lease.held(_THREAD):
        assert await lua.client.get(settings.keyspace.thread_lease_key(_THREAD)) is not None
    assert lua.fresh_opened == 0
    assert lua.client.acquire_attempts() == 1


@in_virtual_time
async def test_a_holder_that_dies_is_taken_over_when_its_lease_ends(lua, monkeypatch):
    settings = ConversationsSettings()
    key = settings.keyspace.thread_lease_key(_THREAD)
    await lua.client.set(key, "crashed-holder", px=60_000)
    waits: list[float] = []

    monkeypatch.setattr(redis_lease_module, "_wait_for_release", _lapse_at_the_wait_end(lua.client, key, waits))
    lease = ThreadTurnLease(lambda: settings)
    async with lease.held(_THREAD):
        assert await lua.client.get(key) != "crashed-holder"
    assert waits == [pytest.approx(60, abs=0.01)]


async def test_a_lease_without_expiry_is_waited_for_one_lease_length(lua, monkeypatch):
    settings = ConversationsSettings()
    key = settings.keyspace.thread_lease_key(_THREAD)
    await lua.client.set(key, "holder-without-expiry")
    waits: list[float] = []

    monkeypatch.setattr(redis_lease_module, "_wait_for_release", _lapse_at_the_wait_end(lua.client, key, waits))
    async with ThreadTurnLease(lambda: settings).held(_THREAD):
        pass
    assert waits == [settings.thread_lease_seconds]


@in_virtual_time
async def test_a_release_during_a_resubscribe_is_not_missed(lua, monkeypatch, caplog):
    settings = ConversationsSettings()
    backoff_gate = _aio.Event()
    backoffs: list[float] = []
    real_sleep = _aio.sleep

    async def _gated_sleep(delay: float) -> None:
        if delay == redis_lease_module._RESUBSCRIBE_BACKOFF_INITIAL:
            backoffs.append(delay)
            await backoff_gate.wait()
        else:
            await real_sleep(delay)

    monkeypatch.setattr(redis_lease_module, "asyncio", _ShimAsyncio(_gated_sleep))
    worker_a, worker_b = ThreadTurnLease(lambda: settings), ThreadTurnLease(lambda: settings)
    a_in, a_release, b_waiting = _aio.Event(), _aio.Event(), _aio.Event()
    holder = _aio.create_task(_hold(worker_a, _THREAD, a_in, a_release))
    await _aio.wait_for(a_in.wait(), WAIT_TIMEOUT_S)
    waiter = _aio.create_task(_wait_and_take(worker_b, _THREAD, b_waiting))
    await _aio.wait_for(b_waiting.wait(), WAIT_TIMEOUT_S)
    await poll_until(lambda: lua.open_subscriptions == 1)

    # The subscription is lost; while the listener backs off, A releases — nobody hears it.
    lua.lose_subscription.set()
    await poll_until(lambda: bool(backoffs))
    assert backoffs == [1.0]
    assert lua.open_subscriptions == 0
    a_release.set()
    await holder
    await real_sleep(0.1)

    # The re-subscribe wakes every waiter, so B re-attempts and takes the released lease.
    backoff_gate.set()
    await _aio.wait_for(waiter, WAIT_TIMEOUT_S)
    assert "thread lease release listener lost its subscription; re-subscribing" in caplog.text


async def test_a_release_during_a_reconnect_the_retry_hides_wakes_the_waiter(lua, monkeypatch):
    # The listener's connection drops and its read reconnects and re-subscribes inside the
    # call, so no error reaches the listener; the release sent in between is never heard.
    settings = ConversationsSettings()
    waits = _record_release_waits(monkeypatch)
    worker_a, worker_b = ThreadTurnLease(lambda: settings), ThreadTurnLease(lambda: settings)
    a_in, a_release, b_waiting = _aio.Event(), _aio.Event(), _aio.Event()
    holder = _aio.create_task(_hold(worker_a, _THREAD, a_in, a_release))
    await wait_reached(a_in, "worker A's hold")
    waiter = _aio.create_task(_wait_and_take(worker_b, _THREAD, b_waiting))
    await wait_reached(b_waiting, "worker B waiting")
    await poll_until(lambda: lua.open_subscriptions == 1)

    lua.drop_under_read.set()
    await wait_reached(lua.dropped, "the dropped subscription")
    a_release.set()
    await holder
    lua.reconnect_gap.set()

    # The reconnect wakes every waiter, so B re-attempts and takes the released lease.
    await _aio.wait_for(waiter, WAIT_TIMEOUT_S)
    assert waits == ["woken"]


async def test_the_listener_subscribes_for_the_first_waiter_and_closes_after_the_last(lua, monkeypatch):
    settings = ConversationsSettings()
    waits = _record_release_waits(monkeypatch)
    holder_lease = ThreadTurnLease(lambda: settings)
    a_in, a_release = _aio.Event(), _aio.Event()
    b_in, b_release = _aio.Event(), _aio.Event()
    holders = [
        _aio.create_task(_hold(holder_lease, "thread-1", a_in, a_release)),
        _aio.create_task(_hold(holder_lease, "thread-2", b_in, b_release)),
    ]
    await wait_reached(a_in, "the first thread's hold")
    await wait_reached(b_in, "the second thread's hold")
    assert lua.open_subscriptions == 0

    w1, w2 = _aio.Event(), _aio.Event()
    waiters = [
        _aio.create_task(_wait_and_take(ThreadTurnLease(lambda: settings), "thread-1", w1)),
        _aio.create_task(_wait_and_take(ThreadTurnLease(lambda: settings), "thread-2", w2)),
    ]
    await wait_reached(w1, "the first waiter's wait")
    await wait_reached(w2, "the second waiter's wait")
    await poll_until(lambda: waits == ["waiting", "waiting"])
    # Two waiters on two threads share this loop's one subscription.
    assert lua.open_subscriptions == 1
    assert lua.fresh_opened == 1

    a_release.set()
    await _aio.wait_for(waiters[0], WAIT_TIMEOUT_S)
    assert lua.open_subscriptions == 1
    b_release.set()
    await _aio.wait_for(waiters[1], WAIT_TIMEOUT_S)
    await _aio.gather(*holders)
    await poll_until(lambda: lua.open_subscriptions == 0)
    # The listener reads on a dedicated connection with no read timeout: it waits for releases indefinitely.
    assert "socket_timeout" not in lua.fresh_settings[0]


async def test_a_first_subscription_that_fails_raises_to_the_waiter(lua, monkeypatch):
    settings = ConversationsSettings()
    waits = _record_release_waits(monkeypatch)
    holder = ThreadTurnLease(lambda: settings)
    a_in, a_release = _aio.Event(), _aio.Event()
    holding = _aio.create_task(_hold(holder, _THREAD, a_in, a_release))
    await wait_reached(a_in, "worker A's hold")

    lua.refuse_subscribe = True
    with pytest.raises(ConnectionError, match="subscribe refused"):
        async with ThreadTurnLease(lambda: settings).held(_THREAD):
            pass

    # The next waiter starts a fresh listener, which subscribes and wakes it on the release.
    b_waiting = _aio.Event()
    waiter = _aio.create_task(_wait_and_take(ThreadTurnLease(lambda: settings), _THREAD, b_waiting))
    await wait_reached(b_waiting, "worker B waiting")
    await poll_until(lambda: waits == ["waiting"])
    a_release.set()
    await holding
    await _aio.wait_for(waiter, WAIT_TIMEOUT_S)
    assert waits == ["woken"]


# -- a hold's end and a wait's limit -----------------------------------------------------------


async def _listeners_ended() -> None:
    """Return once no listener task of this loop is left."""
    await poll_until(lambda: not any(t.get_name().startswith("redis-lease-listener:") for t in _aio.all_tasks()))


async def _taken_within(settings: ConversationsSettings, wait_seconds: float) -> None:
    """Take the thread's lease within ``wait_seconds``; a wait that has no end fails here."""
    lease = ThreadTurnLease(lambda: settings)._lease
    key = settings.keyspace.thread_lease_key(_THREAD)
    async with (
        _aio.timeout(max(wait_seconds, 1) * 100),
        lease.held(key, _THREAD, lost=AssertionError, wait_seconds=wait_seconds),
    ):
        pass


async def test_a_holder_cancelled_again_while_it_releases_leaves_its_lease_free(lua):
    settings = ConversationsSettings()
    key = settings.keyspace.thread_lease_key(_THREAD)
    releasing, release_gate = _aio.Event(), _aio.Event()
    real_execute = lua.client.execute_command

    async def _slow_release(*args: Any, **options: Any) -> Any:
        if "redis_lease:release" in " ".join(str(arg) for arg in args):
            releasing.set()
            await park_until(release_gate)
        return await real_execute(*args, **options)

    lua.client.execute_command = _slow_release
    entered = _aio.Event()
    holder = _aio.create_task(_hold(ThreadTurnLease(lambda: settings), _THREAD, entered, _aio.Event()))
    await wait_reached(entered, "the hold")

    holder.cancel()
    await wait_reached(releasing, "the release")
    holder.cancel()
    with pytest.raises(_aio.CancelledError):
        await _aio.wait_for(holder, WAIT_TIMEOUT_S)
    release_gate.set()

    await poll_until(lambda: lua.server.dbs[0].get(key.encode()) is None)


async def test_a_listener_whose_close_fails_ends_with_its_last_waiter(lua, monkeypatch, caplog):
    settings = ConversationsSettings()
    waits = _record_release_waits(monkeypatch)
    await lua.client.set(settings.keyspace.thread_lease_key(_THREAD), "holder", px=60_000)
    waiter = _aio.create_task(_wait_and_take(ThreadTurnLease(lambda: settings), _THREAD, _aio.Event()))
    await poll_until(lambda: waits == ["waiting"])

    lua.fail_close = True
    waiter.cancel()
    with pytest.raises(_aio.CancelledError):
        await _aio.wait_for(waiter, WAIT_TIMEOUT_S)
    await _listeners_ended()
    assert "closing its connection failed" in caplog.text


@in_virtual_time
async def test_a_wait_ends_at_its_limit_when_the_subscription_is_never_confirmed(lua):
    settings = ConversationsSettings()
    await lua.client.set(settings.keyspace.thread_lease_key(_THREAD), "holder", px=60_000)
    lua.unconfirmed_subscribe = True
    started = _aio.get_running_loop().time()
    with pytest.raises(LeaseWaitExpiredError, match=r"was not taken within 5s"):
        await _taken_within(settings, 5)
    assert _aio.get_running_loop().time() - started == pytest.approx(5)


@in_virtual_time
async def test_a_subscription_never_confirmed_fails_a_wait_without_limit_after_one_lease(lua):
    settings = ConversationsSettings()
    await lua.client.set(settings.keyspace.thread_lease_key(_THREAD), "holder", px=60_000)
    lua.unconfirmed_subscribe = True
    started = _aio.get_running_loop().time()
    with pytest.raises(ConnectionError, match="no subscription confirmation"):
        async with _aio.timeout(settings.thread_lease_seconds * 100), ThreadTurnLease(lambda: settings).held(_THREAD):
            pass
    assert _aio.get_running_loop().time() - started == pytest.approx(settings.thread_lease_seconds)


@pytest.mark.parametrize("answered", [0, 2], ids=["the first try", "a later try"])
@in_virtual_time
async def test_a_wait_ends_at_its_limit_when_a_try_gets_no_answer(lua, monkeypatch, answered: int):
    settings = ConversationsSettings()
    await lua.client.set(settings.keyspace.thread_lease_key(_THREAD), "holder", px=60_000)

    async def _silence(woken: _aio.Event, seconds: float) -> None:
        lua.client.unanswered = {"acquire", "release"}

    monkeypatch.setattr(redis_lease_module, "_wait_for_release", _silence)
    if not answered:
        lua.client.unanswered = {"acquire", "release"}
    started = _aio.get_running_loop().time()
    with pytest.raises(LeaseWaitExpiredError, match=r"was not taken within 5s"):
        await _taken_within(settings, 5)
    assert lua.client.acquire_attempts() == answered + 1
    assert _aio.get_running_loop().time() - started == pytest.approx(5)


async def test_a_hold_with_no_time_to_wait_takes_a_free_lease_and_refuses_a_taken_one(lua):
    settings = ConversationsSettings()
    await _taken_within(settings, 0)
    await lua.client.set(settings.keyspace.thread_lease_key(_THREAD), "holder", px=60_000)
    with pytest.raises(LeaseWaitExpiredError, match=r"was not taken within 0s"):
        await _taken_within(settings, 0)


@pytest.mark.parametrize("failure", [None, ValueError("the turn's own")], ids=["a clean end", "a failed end"])
async def test_a_holder_whose_lease_was_gone_at_its_end_is_told(lua, failure: ValueError | None):
    settings = ConversationsSettings()

    async def _turn() -> None:
        async with ThreadTurnLease(lambda: settings).held(_THREAD):
            await lua.client.delete(settings.keyspace.thread_lease_key(_THREAD))
            if failure is not None:
                raise failure

    with pytest.raises(ThreadLeaseLostError) as told:
        await _turn()
    assert told.value.__cause__ is failure


@in_virtual_time
async def test_refused_settings_leave_a_hold_and_its_result_as_they_are(lua, monkeypatch, caplog):
    settings = ConversationsSettings()
    refused = False

    def _source() -> ConversationsSettings:
        if refused:
            raise ValueError("the refresh is not below the lease")
        return settings

    key = settings.keyspace.thread_lease_key(_THREAD)
    async with ThreadTurnLease(_source).held(_THREAD):
        refused = True
        await _aio.sleep(settings.thread_lease_seconds * 2)
        assert await lua.client.get(key) is not None
        refreshes = lua.client.attempts("refresh")
    assert refreshes >= 2
    assert await lua.client.get(key) is None
    assert "its hold goes on with the last good ones" in caplog.text


@in_virtual_time
async def test_a_holder_whose_refreshes_get_no_answer_loses_its_lease(lua, monkeypatch):
    settings = ConversationsSettings()
    monkeypatch.setattr(redis_lease_module, "monotonic", _aio.get_running_loop().time)
    lua.client.unanswered = {"refresh"}
    with pytest.raises(ThreadLeaseLostError):
        async with ThreadTurnLease(lambda: settings).held(_THREAD):
            await _aio.sleep(settings.thread_lease_seconds * 10)


async def _held_until_lost(settings: ConversationsSettings) -> float:
    """The seconds from a hold's first command until its body is stopped as lost."""
    clock = _aio.get_running_loop().time
    started, stopped = clock(), 0.0

    async def _turn() -> None:
        nonlocal stopped
        async with ThreadTurnLease(lambda: settings).held(_THREAD):
            try:
                await _aio.sleep(settings.thread_lease_seconds * 10)
            finally:
                stopped = clock()

    with pytest.raises(ThreadLeaseLostError):
        await _turn()
    return stopped - started


@pytest.mark.parametrize(("lease_seconds", "refresh_seconds"), [(30, 10), (30, 20), (120, 30)])
@in_virtual_time
async def test_a_holder_whose_refreshes_get_no_answer_stops_as_its_lease_ends(
    lua, monkeypatch, lease_seconds: int, refresh_seconds: int
):
    monkeypatch.setenv("CONVERSATIONS_THREAD_LEASE_SECONDS", str(lease_seconds))
    monkeypatch.setenv("CONVERSATIONS_THREAD_LEASE_REFRESH_SECONDS", str(refresh_seconds))
    settings = ConversationsSettings()
    monkeypatch.setattr(redis_lease_module, "monotonic", _aio.get_running_loop().time)
    lua.client.unanswered = {"refresh"}
    assert await _held_until_lost(settings) == pytest.approx(lease_seconds)


@in_virtual_time
async def test_a_lease_lasts_from_the_sending_of_the_command_that_gave_it(lua, monkeypatch):
    settings = ConversationsSettings()
    monkeypatch.setattr(redis_lease_module, "monotonic", _aio.get_running_loop().time)
    real_execute = lua.client.execute_command

    async def _late_answer(*args: Any, **options: Any) -> Any:
        answer = await real_execute(*args, **options)
        if "redis_lease:acquire" in " ".join(str(arg) for arg in args):
            await _aio.sleep(7)
        return answer

    lua.client.execute_command = _late_answer
    lua.client.unanswered = {"refresh"}
    assert await _held_until_lost(settings) == pytest.approx(settings.thread_lease_seconds)


@pytest.mark.parametrize("step", ["acquire", "refresh", "release"])
@in_virtual_time
async def test_a_command_sent_again_after_a_lost_reply_changes_nothing_for_its_holder(lua, step: str):
    settings = ConversationsSettings()
    real_execute = lua.client.execute_command

    async def _sent_twice(*args: Any, **options: Any) -> Any:
        if f"redis_lease:{step}" in " ".join(str(arg) for arg in args):
            await real_execute(*args, **options)
        return await real_execute(*args, **options)

    lua.client.execute_command = _sent_twice
    started = _aio.get_running_loop().time()
    async with ThreadTurnLease(lambda: settings).held(_THREAD):
        assert _aio.get_running_loop().time() == started
        await _aio.sleep(settings.thread_lease_refresh_seconds * 1.5)
    assert lua.client.attempts(step) == 2
    assert await lua.client.get(settings.keyspace.thread_lease_key(_THREAD)) is None


@in_virtual_time
async def test_a_hold_ends_when_closing_its_cut_refresh_fails(lua):
    settings = ConversationsSettings()
    lua.client.unanswered = {"refresh"}
    lua.client.fail_cut_close = True
    async with _aio.timeout(settings.thread_lease_seconds):
        async with ThreadTurnLease(lambda: settings).held(_THREAD):
            await poll_until(lambda: lua.client.attempts("refresh") == 1)
    await poll_until(lambda: len(_aio.all_tasks()) == 1)


def test_two_loops_get_two_listeners() -> None:
    settings = ConversationsSettings()
    barrier = threading.Barrier(2)
    seen: list[object] = []

    def _run() -> None:
        async def _listener() -> object:
            lease_settings = ThreadTurnLease(lambda: settings)._lease_settings
            listener = redis_lease_module._release_listener(lease_settings, "thread")
            assert redis_lease_module._release_listener(lease_settings, "thread") is listener
            return listener

        async def _both() -> None:
            seen.append(await _listener())
            await _aio.to_thread(barrier.wait, WAIT_TIMEOUT_S)

        _aio.run(_both())

    threads = [threading.Thread(target=_run) for _ in range(2)]
    for thread in threads:
        thread.start()
    poll_until_blocking(lambda: not any(thread.is_alive() for thread in threads))
    assert len(seen) == 2
    assert seen[0] is not seen[1]


async def test_a_stale_release_neither_deletes_nor_publishes(lua):
    settings = ConversationsSettings()
    lease = ThreadTurnLease(lambda: settings)
    key = settings.keyspace.thread_lease_key(_THREAD)
    await lua.client.set(key, "adopter", px=2000)
    pubsub = lua.client.pubsub()
    await pubsub.subscribe(settings.keyspace.thread_lease_released_channel)
    await pubsub.get_message(timeout=WAIT_TIMEOUT_S)

    await lease._lease._release(_hold_of(lease, key, "stale"))
    assert await lua.client.get(key) == "adopter"
    assert await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.05) is None

    await lease._lease._release(_hold_of(lease, key, "adopter"))
    assert await lua.client.get(key) is None
    message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=WAIT_TIMEOUT_S)
    assert message is not None
    assert message["data"] == _THREAD
    await pubsub.aclose()


def test_the_release_channel_lives_under_the_prefix(monkeypatch) -> None:
    monkeypatch.setenv("CONVERSATIONS_PREFIX", "acme")
    assert ConversationsSettings().keyspace.thread_lease_released_channel == "acme:thread_lease_released"


def test_the_removed_poll_setting_refuses_boot(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CONVERSATIONS_THREAD_LEASE_POLL_SECONDS", "0.5")
    with pytest.raises(UnknownOwnedSettingError, match="CONVERSATIONS_THREAD_LEASE_POLL_SECONDS"):
        require_known_owned_settings()


def test_every_conversations_setting_boots(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    monkeypatch.setenv("CONVERSATIONS_SOCKET_TIMEOUT", "5")
    monkeypatch.setenv("CONVERSATIONS_THREAD_LEASE_SECONDS", "120")
    monkeypatch.setenv("CONVERSATIONS_PREFIX", "conversations")
    require_known_owned_settings()
