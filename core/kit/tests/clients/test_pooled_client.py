"""PooledClient pooling + the client_ctx facade — no external driver needed."""

import asyncio

import pytest
from tai42_contract.errors import ClientDisconnectedError

from tai42_kit.clients import ClientSettings, advance_client_epoch, client_ctx, drain_epoch
from tai42_kit.clients.base import _shutdown_all_clients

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
