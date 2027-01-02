"""PooledClient pooling + the client_ctx facade — no external driver needed."""

import asyncio
import threading
from collections.abc import Hashable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import ClassVar

import pytest
from tai42_contract.errors import ClientDisconnectedError

from tai42_kit import client_epoch
from tai42_kit.client_epoch import advance_client_epoch, current_client_epoch
from tai42_kit.clients import ClientSettings, client_ctx, connection_scope, drain_epoch
from tai42_kit.clients.base import _shutdown_all_clients
from tai42_kit.time_testing import park_until, wait_reached

from ._counting_pooled_client import CountingPooledClient, counting_client_class


async def test_current_pools_by_key():
    cls = counting_client_class()
    async with cls().current(url="a") as c1:
        async with cls().current(url="a") as c2:
            assert c1 is c2  # same key -> one pooled connection
        async with cls().current(url="b") as c3:
            assert c3 is not c1  # different key -> separate connection
    assert cls.created == 2


def test_current_pools_by_key_per_loop():
    # The loop-keyed isolation invariant: the same class + key resolves to one
    # shared connection WITHIN a loop, but each event loop gets its own pooled
    # connection (async pools bind to the loop that created them).
    cls = counting_client_class()
    seen = []

    async def _use():
        async with cls().current(url="a") as c1:
            async with cls().current(url="a") as c2:
                assert c1 is c2  # same loop + same key -> one shared connection
            seen.append(c1)

    asyncio.run(_use())
    asyncio.run(_use())

    # Two separate loops -> two distinct pooled connections for the same key.
    assert len(seen) == 2
    assert seen[0] is not seen[1]
    assert cls.created == 2


_caller_state: ContextVar[str] = ContextVar("caller_state", default="none")


@contextmanager
def _under(scope: Hashable | None) -> Iterator[None]:
    token = connection_scope.set(scope)
    try:
        yield
    finally:
        connection_scope.reset(token)


class _ContextRecordingClient(CountingPooledClient):
    """Keeps, on its class, the scope and the caller's state each creation saw."""

    per_scope: ClassVar[bool]
    created_in: ClassVar[list[tuple[Hashable | None, str]]]

    def _per_scope(self, **kwargs):
        return self.per_scope

    async def _create(self, **kwargs):
        self.created_in.append((connection_scope.get(), _caller_state.get()))
        return await super()._create(**kwargs)


def _context_recording_class(*, per_scope: bool) -> type[_ContextRecordingClient]:
    """A fresh subclass, so its pool and its record start empty."""

    class _Recording(_ContextRecordingClient):
        pass

    _Recording.per_scope = per_scope
    _Recording.created_in = []
    return _Recording


async def test_each_scope_leases_a_client_of_its_own():
    cls = counting_client_class()
    leased = []
    for scope in ("A", "B", "A", None):
        with _under(scope):
            async with cls().current(url="a") as client:
                leased.append(client)
    first, other, again, plain = leased
    assert again is first
    assert len({id(client) for client in (first, other, plain)}) == 3
    assert cls.created == 3


async def test_a_client_is_created_under_its_scope_and_nothing_else_of_its_callers():
    cls = _context_recording_class(per_scope=True)
    token = _caller_state.set("set")
    try:
        with _under("A"):
            async with cls().current(url="a"):
                pass
        async with cls().current(url="a"):
            pass
    finally:
        _caller_state.reset(token)
    assert cls.created_in == [("A", "none"), (None, "none")]


async def test_a_class_not_leased_per_scope_shares_one_client_and_sees_no_scope():
    cls = _context_recording_class(per_scope=False)
    with _under("A"):
        async with cls().current(url="a") as scoped:
            pass
    async with cls().current(url="a") as plain:
        assert plain is scoped
    assert cls.created_in == [(None, "none")]


async def test_close_closes_the_client_of_the_current_scope_alone():
    cls = counting_client_class()
    async with cls().current(url="a") as plain:
        pass
    with _under("A"):
        async with cls().current(url="a") as scoped:
            pass
        await cls().close(url="a")
    assert (scoped.closed, plain.closed) == (True, False)


async def test_close_where_drops_the_identitys_client_of_every_scope():
    cls = counting_client_class()
    async with cls().current(url="a") as plain:
        pass
    with _under("A"):
        async with cls().current(url="a") as scoped:
            pass
    assert await cls().close_where(lambda identity: identity == {"url": "a"}) == 2
    assert (scoped.closed, plain.closed) == (True, True)


async def test_close_drops_pooled_connection():
    cls = counting_client_class()
    async with cls().current(url="a"):
        pass
    await cls().close(url="a")
    assert cls.closed == 1
    # next use rebuilds
    async with cls().current(url="a"):
        pass
    assert cls.created == 2


async def test_close_where_drops_every_pooled_connection_its_match_accepts():
    cls = counting_client_class()
    for url, user in (("a", "alice"), ("a", "bob"), ("b", "alice")):
        async with cls().current(url=url, user=user):
            pass
    assert await cls().close_where(lambda identity: identity["url"] == "a") == 2
    assert cls.closed == 2
    async with cls().current(url="b", user="alice"):
        pass
    assert cls.created == 3


async def test_close_where_closes_every_match_when_an_earlier_close_raises():
    cls = counting_client_class()

    class _FailingFirstClose(cls):
        async def _close(self, client):
            if client.kwargs["user"] == "alice":
                raise RuntimeError("close failed")
            await super()._close(client)

    users = ("alice", "bob", "carol")
    for user in users:
        async with _FailingFirstClose().current(url="a", user=user):
            pass
    with pytest.raises(ExceptionGroup) as raised:
        await _FailingFirstClose().close_where(lambda identity: identity["url"] == "a")
    assert [str(e) for e in raised.value.exceptions] == ["close failed"]
    assert _FailingFirstClose.closed == 2
    for user in users:
        async with _FailingFirstClose().current(url="a", user=user):
            pass
    assert _FailingFirstClose.created == 6


async def _close(cls, url: str) -> None:
    await cls().close(url=url)


async def _close_where(cls, url: str) -> None:
    assert await cls().close_where(lambda identity: identity["url"] == url) == 1


both_evictions = pytest.mark.parametrize("evict", [_close, _close_where], ids=["close", "close_where"])


@both_evictions
async def test_an_evicted_client_still_held_closes_on_its_last_release_and_a_new_lease_builds_another(evict):
    cls = counting_client_class()
    first, second = cls().current(url="a"), cls().current(url="a")
    held = await first.__aenter__()
    assert await second.__aenter__() is held
    await evict(cls, "a")
    assert held.closed is False
    async with cls().current(url="a") as rebuilt:
        assert rebuilt is not held
    await first.__aexit__(None, None, None)
    assert held.closed is False
    await second.__aexit__(None, None, None)
    assert held.closed is True
    assert rebuilt.closed is False
    assert (cls.created, cls.closed) == (2, 1)


@both_evictions
async def test_an_evicted_client_still_held_is_closed_once_by_the_shutdown(evict):
    cls = counting_client_class()
    async with cls().current(url="a") as held:
        await evict(cls, "a")
        await _shutdown_all_clients()
        assert held.closed is True
    assert cls.closed == 1


@both_evictions
async def test_an_evicted_client_whose_epoch_retires_while_held_closes_on_its_last_release(evict):
    cls = counting_client_class()
    async with cls().current(url="a") as held:
        await evict(cls, "a")
        await drain_epoch(advance_client_epoch(), 0.0)
        assert held.closed is False
    assert held.closed is True
    assert cls.closed == 1


@both_evictions
async def test_a_disconnection_on_an_evicted_client_closes_it_once(evict):
    cls = counting_client_class()

    async def lose_the_evicted_client() -> None:
        async with cls().current(url="a"):
            await evict(cls, "a")
            raise ConnectionError("the server went away")

    async with cls().current(url="a") as held:
        with pytest.raises(ClientDisconnectedError):
            await lose_the_evicted_client()
        assert held.closed is True
    await _shutdown_all_clients()
    assert cls.closed == 1


async def _stop_pooled(cls) -> None:
    await _shutdown_all_clients()


async def _stop_evicted(cls) -> None:
    assert await cls().close_where(lambda identity: True) == 2
    await _shutdown_all_clients()


async def _drain_past_its_deadline(cls) -> None:
    await drain_epoch(advance_client_epoch(), 0.0)


@pytest.mark.parametrize("close_all", [_stop_pooled, _stop_evicted, _drain_past_its_deadline])
async def test_a_client_lost_while_an_earlier_one_is_closing_is_closed_once(close_all):
    closing_first, first_may_close = asyncio.Event(), asyncio.Event()
    closed: list[str] = []

    class _SlowFirstClose(counting_client_class()):
        async def _close(self, client):
            closed.append(client.kwargs["url"])
            if client.kwargs["url"] == "first":
                closing_first.set()
                await park_until(first_may_close)
            await super()._close(client)

    first, second = _SlowFirstClose().current(url="first"), _SlowFirstClose().current(url="second")
    await first.__aenter__()
    await second.__aenter__()
    closing = asyncio.create_task(close_all(_SlowFirstClose))
    await wait_reached(closing_first, "the first client's close")
    with pytest.raises(ClientDisconnectedError):
        await second.__aexit__(ConnectionError, ConnectionError("the server went away"), None)
    first_may_close.set()
    await closing
    await first.__aexit__(None, None, None)
    assert closed == ["first", "second"]


async def _close_where_while_creating(cls, url: str) -> None:
    assert await cls().close_where(lambda identity: identity["url"] == url) == 0


both_evictions_while_creating = pytest.mark.parametrize(
    "evict", [_close, _close_where_while_creating], ids=["close", "close_where"]
)


@both_evictions_while_creating
async def test_a_client_evicted_while_it_is_created_serves_its_first_caller_alone(evict):
    creating, may_finish = asyncio.Event(), asyncio.Event()

    class _SlowFirstCreate(counting_client_class()):
        async def _create(self, **kwargs):
            conn = await super()._create(**kwargs)
            if not creating.is_set():
                creating.set()
                await park_until(may_finish)
            return conn

    leases = [_SlowFirstCreate().current(url="a") for _ in range(3)]
    first = asyncio.create_task(leases[0].__aenter__())
    await wait_reached(creating, "the first creation")
    waiting = asyncio.create_task(leases[1].__aenter__())
    await asyncio.sleep(0)  # the second caller now waits on the first one's creation
    await evict(_SlowFirstCreate, "a")
    later = asyncio.create_task(leases[2].__aenter__())
    may_finish.set()
    evicted, rebuilt = await first, await waiting
    assert rebuilt is not evicted
    assert await later is rebuilt
    assert evicted.closed is False
    await leases[0].__aexit__(None, None, None)
    assert evicted.closed is True
    for lease in leases[1:]:
        await lease.__aexit__(None, None, None)
    assert rebuilt.closed is False
    assert (_SlowFirstCreate.created, _SlowFirstCreate.closed) == (2, 1)


@both_evictions_while_creating
async def test_a_client_evicted_while_it_is_created_is_closed_once_when_its_first_caller_is_cancelled(evict):
    creating, may_finish, created = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class _SignallingClient(counting_client_class()):
        async def _create(self, **kwargs):
            creating.set()
            await park_until(may_finish)
            conn = await super()._create(**kwargs)
            created.set()
            return conn

    caller = asyncio.create_task(_SignallingClient().current(url="a").__aenter__())
    await wait_reached(creating, "the creation's start")
    await evict(_SignallingClient, "a")
    may_finish.set()
    # Woken before the caller, whose wake-up is queued only once the creation has finished.
    await wait_reached(created, "the end of the creation")
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert (_SignallingClient.created, _SignallingClient.closed) == (1, 1)
    await _shutdown_all_clients()
    assert _SignallingClient.closed == 1


@both_evictions_while_creating
async def test_a_caller_that_waited_on_an_evicted_creation_pools_the_client_it_creates(evict):
    creating, may_finish = asyncio.Event(), asyncio.Event()

    class _SlowFirstCreate(counting_client_class()):
        async def _create(self, **kwargs):
            conn = await super()._create(**kwargs)
            if not creating.is_set():
                creating.set()
                await park_until(may_finish)
            return conn

    first, second = _SlowFirstCreate().current(url="a"), _SlowFirstCreate().current(url="a")
    entering = asyncio.create_task(first.__aenter__())
    await wait_reached(creating, "the first creation")
    waiting = asyncio.create_task(second.__aenter__())
    await asyncio.sleep(0)  # the second caller now waits on the first one's creation
    await evict(_SlowFirstCreate, "a")
    may_finish.set()
    await entering
    rebuilt = await waiting
    for lease in (first, second):
        await lease.__aexit__(None, None, None)
    async with _SlowFirstCreate().current(url="a") as reused:
        assert reused is rebuilt
    assert (_SlowFirstCreate.created, _SlowFirstCreate.closed) == (2, 1)


@both_evictions_while_creating
async def test_an_eviction_leaves_another_key_s_creation_alone(evict):
    creating, may_finish = asyncio.Event(), asyncio.Event()

    class _SlowCreate(counting_client_class()):
        async def _create(self, **kwargs):
            creating.set()
            await park_until(may_finish)
            return await super()._create(**kwargs)

    lease = _SlowCreate().current(url="b")
    entering = asyncio.create_task(lease.__aenter__())
    await wait_reached(creating, "the creation of the other key's client")
    await evict(_SlowCreate, "a")
    may_finish.set()
    created = await entering
    await lease.__aexit__(None, None, None)
    async with _SlowCreate().current(url="b") as reused:
        assert reused is created
    assert (_SlowCreate.created, _SlowCreate.closed) == (1, 0)


class _LockFailingASecondTake:
    """A plain lock whose holder fails when it takes it again, where the real one would hang the process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._holder: int | None = None

    def __enter__(self) -> None:
        if self._holder == threading.get_ident():
            raise AssertionError("the thread that holds the client epoch takes it again")
        self._lock.acquire()
        self._holder = threading.get_ident()

    def __exit__(self, *_exc: object) -> None:
        self._holder = None
        self._lock.release()


@pytest.fixture
def _second_take_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_epoch, "_epoch_lock", _LockFailingASecondTake())


async def _drain_current_epoch() -> None:
    await drain_epoch(advance_client_epoch(), 0.0)


@pytest.mark.parametrize(
    ("close_all", "evicted"),
    [(_shutdown_all_clients, False), (_shutdown_all_clients, True), (_drain_current_epoch, False)],
    ids=["stop_pooled", "stop_evicted", "drain"],
)
async def test_a_client_whose_class_takes_a_constructor_argument_is_closed_with_the_others(close_all, evicted):
    class _TakesAnArgument(counting_client_class()):
        def __init__(self, region: str) -> None:
            self.region = region

    ordinary = counting_client_class()
    async with _TakesAnArgument("north").current(url="a") as first, ordinary().current(url="a") as second:
        if evicted:
            await _TakesAnArgument("north").close(url="a")
        await close_all()
        assert (first.closed, second.closed) == (True, True)
    assert (_TakesAnArgument.closed, ordinary.closed) == (1, 1)


@pytest.mark.usefixtures("_second_take_fails")
async def test_close_where_s_match_may_read_the_client_epoch():
    creating, may_finish = asyncio.Event(), asyncio.Event()

    class _SlowSecondCreate(counting_client_class()):
        async def _create(self, **kwargs):
            if kwargs["url"] == "creating":
                creating.set()
                await park_until(may_finish)
            return await super()._create(**kwargs)

    async with _SlowSecondCreate().current(url="pooled") as pooled:
        pass
    lease = _SlowSecondCreate().current(url="creating")
    entering = asyncio.create_task(lease.__aenter__())
    await wait_reached(creating, "the second client's creation")
    epoch = current_client_epoch()
    assert await _SlowSecondCreate().close_where(lambda identity: current_client_epoch() == epoch) == 1
    assert pooled.closed is True
    may_finish.set()
    created = await entering
    assert created.closed is False
    await lease.__aexit__(None, None, None)
    assert created.closed is True


async def test_fresh_path_builds_and_closes_off_pool():
    cls = counting_client_class()
    async with client_ctx(cls, fresh=True, url="a") as conn:
        assert conn.closed is False
    assert cls.created == 1
    assert cls.closed == 1


async def test_client_ctx_uses_settings_kwargs():
    cls = counting_client_class()

    class _Settings(ClientSettings):
        def client_kwargs(self):
            return {"url": "from-settings"}

    async with client_ctx(cls, _Settings()) as conn:
        assert conn.kwargs == {"url": "from-settings"}


async def test_shutdown_all_clients_closes_live_pools():
    cls = counting_client_class()
    async with cls().current(url="a"):
        pass
    async with cls().current(url="b"):
        pass
    await _shutdown_all_clients()
    assert cls.closed == 2


def _make_identity_client_cls():
    """A subclass whose identity is ``url`` alone, with ``size`` a build option."""

    class _IdentityClient(CountingPooledClient):
        def _identity(self, **kwargs):
            return {"url": kwargs["url"]}

    return _IdentityClient


async def test_default_identity_is_all_kwargs():
    # The base identity is every non-passenger kwarg, so a differing kwarg keys a different pool.
    cls = counting_client_class()
    base = cls()
    assert base._identity(url="a", size=1) == {"url": "a", "size": 1}
    async with cls().current(url="a", size=1) as c1, cls().current(url="a", size=2) as c2:
        assert c1 is not c2  # size is identity for the base -> a separate pool


async def test_identity_shares_pool_across_build_options():
    # Same identity, same build options: one pooled client, reused (identical
    # re-request shares the entry).
    cls = _make_identity_client_cls()
    async with cls().current(url="a", size=1) as c1, cls().current(url="a", size=1) as c2:
        assert c1 is c2
    assert cls.created == 1


async def test_conflicting_build_options_for_one_identity_raise_naming_both():
    # Same identity, different build options: a configuration conflict raised loudly,
    # naming both the recorded and the requested option sets — never a second pool.
    cls = _make_identity_client_cls()
    async with cls().current(url="a", size=1):
        with pytest.raises(ValueError, match="build options") as excinfo:
            async with cls().current(url="a", size=2):
                pass
    message = str(excinfo.value)
    assert "size" in message
    assert "1" in message
    assert "2" in message
    assert cls.created == 1  # the conflicting request never built a second client


async def test_fresh_bypasses_the_conflict_guard():
    # The fresh path builds outside the cache, so two fresh clients with the same
    # identity and different build options each build independently — no conflict.
    cls = _make_identity_client_cls()
    async with (
        client_ctx(cls, fresh=True, url="a", size=1) as c1,
        client_ctx(cls, fresh=True, url="a", size=2) as c2,
    ):
        assert c1 is not c2
    assert cls.created == 2
    assert cls.closed == 2
