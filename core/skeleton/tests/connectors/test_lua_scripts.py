"""End-to-end execution of the load-bearing Redis Lua scripts.

The cache's coherence fences (version-fenced set-if-newer, delete tombstone, the drop of an
outdated entry) and the connection lock's compare-and-delete release are Lua run server-side by
Redis; this module runs their real text against a Lua-capable Redis stand-in
(``fakeredis[lua]``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from fakeredis import aioredis
from tai42_kit.clients.testing import client_ctx_yielding

import tai42_skeleton.connectors.runtime.locks as locks
import tai42_skeleton.connectors.store.connection_cache as connection_cache
from tai42_skeleton.connectors.runtime.locks import _lock_key, _release
from tai42_skeleton.connectors.settings import connector_store_settings
from tai42_skeleton.connectors.store.connection_cache import ConnectionCache
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore
from tai42_skeleton.utils.redis_typing import awaited

from ._connections_pg import FakePg, FlakyRedis, stored, wire_store
from .conftest import CID


@pytest.fixture
async def lua_redis(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[aioredis.FakeRedis]:
    """A Lua-executing fake Redis wired behind the cache's + lock's client_ctx."""
    client = aioredis.FakeRedis()
    fake_client_ctx = client_ctx_yielding(client)
    monkeypatch.setattr(connection_cache, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(locks, "client_ctx", fake_client_ctx)
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
def cache(lua_redis: aioredis.FakeRedis) -> ConnectionCache:
    return ConnectionCache(connector_store_settings())


async def _entry(client: aioredis.FakeRedis) -> tuple[bytes | None, bytes | None]:
    """The entry's (blob, version) fields."""
    entry = await awaited(client.hgetall(f"connectors:rec:{CID}"))
    return entry.get(b"blob"), entry.get(b"ver")


# -- set-if-newer --------------------------------------------------------------


@pytest.mark.parametrize(
    ("standing", "incoming", "kept"),
    [(None, 1, b"incoming"), (1, 2, b"incoming"), (5, 3, b"standing"), (4, 4, b"standing")],
    ids=["absent", "newer", "older", "equal"],
)
async def test_an_entry_is_installed_over_an_older_one_alone(lua_redis, cache, standing, incoming, kept):
    if standing is not None:
        await cache.install(stored(blob=b"standing"), standing)
    await cache.install(stored(blob=b"incoming"), incoming)
    assert await _entry(lua_redis) == (kept, str(max(standing or 0, incoming)).encode())


async def test_a_clock_read_version_is_compared_exactly(lua_redis, cache):
    version = 1_900_000_000_000_001
    await cache.install(stored(blob=b"first"), version)
    await cache.install(stored(blob=b"second"), version + 1)
    assert await _entry(lua_redis) == (b"second", str(version + 1).encode())


async def test_an_installed_entry_expires(lua_redis, cache):
    await cache.install(stored(), 1)
    assert 0 < await lua_redis.ttl(f"connectors:rec:{CID}") <= 60


# -- tombstone ------------------------------------------------------------------


@pytest.mark.parametrize("standing", [None, 5, 7], ids=["absent", "older", "equal"])
async def test_a_tombstone_leaves_the_version_alone(lua_redis, cache, standing):
    if standing is not None:
        await cache.install(stored(), standing)
    await cache.tombstone(CID, 7)
    assert await _entry(lua_redis) == (None, b"7")
    assert await lua_redis.ttl(f"connectors:rec:{CID}") > 60
    await cache.install(stored(blob=b"loaded before the delete"), 7)
    assert await _entry(lua_redis) == (None, b"7")


async def test_a_tombstone_older_than_the_entry_is_a_no_op(lua_redis, cache):
    await cache.install(stored(), 9)
    await cache.tombstone(CID, 4)
    assert await _entry(lua_redis) == (b"sealed", b"9")


# -- the drop of an outdated entry ------------------------------------------------


async def test_the_entry_serving_the_blob_is_dropped_alone(lua_redis, cache):
    await cache.install(stored(blob=b"newer"), 2)
    await cache.drop_served(CID, b"older")
    assert await _entry(lua_redis) == (b"newer", b"2")
    await cache.drop_served(CID, b"newer")
    assert await _entry(lua_redis) == (None, None)
    await cache.tombstone(CID, 3)
    await cache.drop_served(CID, b"newer")
    assert await _entry(lua_redis) == (None, b"3")


# -- lock release (runtime/locks._RELEASE_LUA) ------------------------------


async def test_release_deletes_only_when_token_matches(lua_redis):
    key = _lock_key(CID)
    await lua_redis.set(key, "our-token")
    await _release(CID, "our-token")
    assert await lua_redis.get(key) is None


async def test_release_leaves_lock_held_by_another_token(lua_redis):
    """A later holder acquired the lock after our PX expired — the compare-and-
    delete must not delete their lock."""
    key = _lock_key(CID)
    await lua_redis.set(key, "later-holder")
    await _release(CID, "our-token")
    assert await lua_redis.get(key) == b"later-holder"


# -- a restore's write-back against a racing read-populate -------------------------
#
# A read-populate is ``get``'s cache-miss path: it loads the row at V from Postgres and installs
# it. The restore writes the row at V+1 and then installs (or tombstones) V+1. Whatever order
# the two take, the cache ends at V+1.


@pytest.fixture
def restoring(monkeypatch: pytest.MonkeyPatch) -> tuple[RedisPgConnectorTokenStore, FlakyRedis, FakePg]:
    """The store over a table holding the row at version 1."""
    redis, pg = wire_store(monkeypatch)
    pg.keep(stored(blob=b"old"), version=1)
    return RedisPgConnectorTokenStore(), redis, pg


async def test_a_refill_at_the_old_version_before_the_restore_is_overtaken(restoring):
    store, redis, pg = restoring
    await store.get(CID)
    assert await _entry(redis.real) == (b"old", b"1")
    await store.restore([stored(blob=b"restored")], overwrite=True)
    assert await _entry(redis.real) == (b"restored", str(pg.version(CID)).encode())


async def test_a_refill_at_the_old_version_after_the_restore_is_a_no_op(restoring):
    store, redis, pg = restoring
    await store.restore([stored(blob=b"restored")], overwrite=True)
    await store._cache.install(stored(blob=b"old"), 1)
    assert await _entry(redis.real) == (b"restored", str(pg.version(CID)).encode())


async def test_a_refill_between_the_commit_and_the_write_back_holds(restoring, monkeypatch):
    store, redis, pg = restoring
    install = store._cache.install
    refilled: list[bytes | None] = []

    async def refill_then_install(connection, version):
        if not refilled:
            refilled.append(None)
            await store.get(CID)
            refilled[0] = (await _entry(redis.real))[0]
        await install(connection, version)

    monkeypatch.setattr(store._cache, "install", refill_then_install)
    await store.restore([stored(blob=b"restored")], overwrite=True)
    assert refilled == [b"restored"]
    assert await _entry(redis.real) == (b"restored", str(pg.version(CID)).encode())


async def test_a_lapsed_restored_row_fences_a_late_refill(restoring):
    store, redis, pg = restoring
    await store.restore(
        [stored(blob=b"lapsed", session_expires_at=datetime.now(UTC) - timedelta(days=1))], overwrite=True
    )
    await store._cache.install(stored(blob=b"old"), 1)
    assert await _entry(redis.real) == (None, str(pg.version(CID)).encode())
    assert await store.get(CID) is None
