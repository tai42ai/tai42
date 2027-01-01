"""The built-in stores' registrations and the saver chokepoint: provider selection, conn-string
resolution, the benign-setup-race guard, redis client ownership, and the serialization guard.

The memory store is real (in-process, no I/O). The redis/sqlite/postgres stores are mocked at their
import seam — sqlite/postgres modules are injected into sys.modules, redis attributes are patched on
the real module. No real Redis/Postgres/SQLite connection is opened.
"""

import os
import sys
import types
from dataclasses import dataclass
from typing import Any, TypedDict, cast

import langgraph.checkpoint.redis as redis_saver_mod
import pytest

from tai42_kit.llm.checkpoint import checkpoint as cp
from tai42_kit.llm.checkpoint import checkpoint_provider
from tai42_kit.llm.checkpoint.errors import CheckpointSerializationError
from tai42_kit.llm.checkpoint.stores import postgres as postgres_store_mod
from tai42_kit.llm.checkpoint.stores import redis as redis_store_mod
from tai42_kit.llm.checkpoint.stores import sqlite as sqlite_store_mod
from tai42_kit.settings import NotConfiguredError

from .conftest import client_target, install_fake_named_pool, install_refusing_probe, install_spy_client, redis_retry_of

pytestmark = pytest.mark.usefixtures("noop_monitoring")


@pytest.fixture(autouse=True)
def _no_store_side_effects(monkeypatch):
    """Keep the resource builders off the store-format gate, the SQL ledgers and the value table.

    Each is tested on its own.
    """

    async def _no_gate(registration, resource):
        return None

    async def _no_table(self):
        return None

    monkeypatch.setattr(cp, "ensure_store_format", _no_gate)
    for cls in (
        sqlite_store_mod.SqliteFinishedThreadLedger,
        sqlite_store_mod.SqliteCheckpointValueStore,
        postgres_store_mod.PostgresFinishedThreadLedger,
        postgres_store_mod.PostgresCheckpointValueStore,
    ):
        monkeypatch.setattr(cls, "setup", _no_table)


def _use_fake_redis_saver(monkeypatch, saver_cls):
    """Build the redis checkpoint on ``saver_cls`` in place of the kit's guarded Redis saver."""
    from tai42_kit.llm.checkpoint import redis_saver

    if not hasattr(saver_cls, "serde"):
        saver_cls.serde = None
    monkeypatch.setattr(redis_saver, "GuardedAsyncRedisSaver", saver_cls)


# --------------------------------------------------------------------------- #
# create_checkpoint_resource — each store's registration opens it
# --------------------------------------------------------------------------- #
async def test_memory_resource_returns_saver_and_noop_close():
    from langgraph.checkpoint.memory import InMemorySaver

    resource, closer = await cp.create_checkpoint_resource("memory")
    assert resource.provider == "memory"
    assert isinstance(resource.handle, InMemorySaver)
    assert await resource.values.held_digests("any") == set()
    await closer()  # no-op, must not raise


async def test_unsupported_provider_raises():
    from tai42_kit.llm.checkpoint.providers import UnknownCheckpointProviderError

    with pytest.raises(UnknownCheckpointProviderError, match="Unsupported checkpoint provider: 'bogus'"):
        await cp.create_checkpoint_resource("bogus")


async def test_sqlite_requires_conn_string():
    with pytest.raises(ValueError, match="the sqlite checkpoint store has no default connection"):
        await cp.create_checkpoint_resource("sqlite", None)


async def test_postgres_none_conn_string_raises_named_error_without_identity():
    # None + postgres falls back to the base Postgres DSN, which raises a named
    # error naming PG_HOST when its identity is unset (env is cleared by the
    # autouse suite fixture).
    with pytest.raises(NotConfiguredError, match="Postgres connection is not configured"):
        await cp.create_checkpoint_resource("postgres", None)


async def test_redis_none_conn_string_raises_named_error_without_url(monkeypatch):
    # None + redis falls back to the base Redis URL; with none configured the
    # named error fires BEFORE the langgraph import (a fake module without
    # AsyncRedisSaver would fail to import, so reaching the named error proves the
    # guard runs first).
    fake_mod: Any = types.ModuleType("langgraph.checkpoint.redis")
    monkeypatch.setitem(sys.modules, "langgraph.checkpoint.redis", fake_mod)
    with pytest.raises(NotConfiguredError, match="LLM_PROVIDER_CHECKPOINT_CONN_STRING") as excinfo:
        await cp.create_checkpoint_resource("redis", None)
    message = str(excinfo.value)
    assert message == redis_store_mod.REDIS_CHECKPOINT_NOT_CONFIGURED_MESSAGE
    assert message == (
        "the Redis checkpoint is not configured: set "
        "LLM_PROVIDER_CHECKPOINT_CONN_STRING (or the base Redis URL "
        "REDIS_URL / TAI_DEFAULT_REDIS_URL). The target Redis must provide "
        "the JSON and search modules (RedisJSON + RediSearch); a plain Redis "
        "fails mid-run on FT.* commands."
    )


async def test_redis_none_conn_string_resolves_from_tai_default(monkeypatch):
    # None + redis + a TAI_DEFAULT_REDIS_URL (and NO bare REDIS_URL — the autouse
    # env fixture clears it) resolves the checkpoint end-to-end from the shared
    # namespace: the client the saver is handed is pointed at that resolved URL.
    monkeypatch.setenv("TAI_DEFAULT_REDIS_URL", "redis://shared:6379/0")
    assert "REDIS_URL" not in os.environ
    setups = []

    class _FakeSaver:
        # Keyword-only ``redis_client``, no ``redis_url``: a kit that went back to
        # handing over a URL would not construct.
        def __init__(self, *, redis_client, search_client, ttl=None):
            self.redis_client = redis_client

        async def asetup(self):
            setups.append(client_target(self.redis_client))

        async def __aexit__(self, *exc):
            pass

    _use_fake_redis_saver(monkeypatch, _FakeSaver)

    resource, closer = await cp.create_checkpoint_resource("redis", None)
    assert client_target(resource.handle.saver.redis_client) == "shared:6379/0"
    assert resource.handle.client is resource.handle.saver.redis_client
    assert setups == ["shared:6379/0"]
    await closer()


async def test_postgres_none_conn_string_resolves_from_base_pg_settings(monkeypatch):
    # None + postgres resolves to the base Postgres DSN, so the pool is opened
    # against the identity from the base ``PG_*`` namespace.
    monkeypatch.setenv("PG_HOST", "shared-db")
    monkeypatch.setenv("PG_PASSWORD", "shared-secret")
    captured, _closed = install_fake_named_pool(monkeypatch)

    class _FakeSaver:
        def __init__(self, conn):
            pass

        async def setup(self):
            pass

    saver_mod: Any = types.ModuleType("langgraph.checkpoint.postgres.aio")
    saver_mod.AsyncPostgresSaver = _FakeSaver
    monkeypatch.setitem(sys.modules, "langgraph.checkpoint.postgres.aio", saver_mod)

    _resource, closer = await cp.create_checkpoint_resource("postgres", None)
    assert captured["conninfo"].startswith("postgresql://")
    assert "shared-db" in captured["conninfo"]
    # The base-namespace pool is named for the checkpoint role, sized from the base
    # Postgres deployment settings, and its fill is awaited here through the shared seam.
    assert captured["name"] == "postgres@shared-db/postgres:checkpoint"
    assert captured["min_size"] == 2
    assert captured["max_size"] == 10
    assert captured["open_wait"] is True
    await closer()


async def test_redis_resource_setup_called(monkeypatch):
    setups = []

    class _FakeSaver:
        def __init__(self, *, redis_client, search_client, ttl=None):
            self.redis_client = redis_client
            self.ttl = ttl
            self.closed = False

        async def asetup(self):
            setups.append(client_target(self.redis_client))

        async def __aexit__(self, *exc):
            self.closed = True

    _use_fake_redis_saver(monkeypatch, _FakeSaver)

    resource, closer = await cp.create_checkpoint_resource("redis", "redis://h:6379/0")
    assert isinstance(resource.handle.saver, _FakeSaver)
    assert setups == ["h:6379/0"]
    await closer()
    # The closer tears the saver down (releasing its indexes), not a no-op.
    assert resource.handle.saver.closed is True


def _capture_redis_saver(monkeypatch) -> list[Any]:
    """Build the Redis checkpoint on a fake saver that records the client it is handed."""
    clients: list[Any] = []

    class _FakeSaver:
        def __init__(self, *, redis_client, search_client, ttl=None):
            clients.append(redis_client)

        async def asetup(self):
            pass

        async def __aexit__(self, *exc):
            pass

    _use_fake_redis_saver(monkeypatch, _FakeSaver)
    return clients


async def test_redis_checkpoint_on_the_base_namespace_carries_its_retry_and_timeouts(monkeypatch):
    from tai42_kit.clients.impl.redis import _LoggedAsyncRetry

    monkeypatch.setenv("REDIS_URL", "redis://base:6379/0")
    monkeypatch.setenv("RETRY_ATTEMPTS", "2")
    monkeypatch.setenv("SOCKET_TIMEOUT", "3")
    monkeypatch.setenv("SOCKET_CONNECT_TIMEOUT", "2")
    clients = _capture_redis_saver(monkeypatch)

    _resource, closer = await cp.create_checkpoint_resource("redis", None)
    kwargs = clients[0].connection_pool.connection_kwargs
    retry = redis_retry_of(clients[0])
    assert isinstance(retry, _LoggedAsyncRetry)
    assert retry._budget == 2
    assert retry._label == "REDIS_URL"
    assert kwargs["socket_timeout"] == 3
    assert kwargs["socket_connect_timeout"] == 2
    assert kwargs["decode_responses"] is False
    await closer()


async def test_redis_checkpoint_on_its_own_conn_string_reads_its_own_namespace(monkeypatch):
    from tai42_kit.clients.impl.redis import _LoggedAsyncRetry

    # The base namespace is set to other values and must not be read; no base URL is set.
    monkeypatch.setenv("RETRY_ATTEMPTS", "5")
    monkeypatch.setenv("REDIS_MAX_CONNECTIONS", "7")
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_RETRY_ATTEMPTS", "2")
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_SOCKET_TIMEOUT", "3")
    assert "REDIS_URL" not in os.environ
    assert "TAI_DEFAULT_REDIS_URL" not in os.environ
    clients = _capture_redis_saver(monkeypatch)

    _resource, closer = await cp.create_checkpoint_resource("redis", "redis://own:6390/4")
    client = clients[0]
    retry = redis_retry_of(client)
    assert isinstance(retry, _LoggedAsyncRetry)
    assert retry._budget == 2
    assert retry._label == "LLM_PROVIDER_CHECKPOINT_CONN_STRING"
    assert client.connection_pool.connection_kwargs["socket_timeout"] == 3
    assert client_target(client) == "own:6390/4"
    # redis-py's own pool cap: the conn string's door sets no pool size.
    assert client.connection_pool.max_connections == 2**31
    await closer()


async def test_redis_checkpoint_on_its_own_conn_string_with_no_options_has_no_retry(monkeypatch):
    clients = _capture_redis_saver(monkeypatch)
    _resource, closer = await cp.create_checkpoint_resource("redis", "redis://own:6390/4")
    assert redis_retry_of(clients[0]) is None
    await closer()


class _FakePostgresSaver:
    def __init__(self, conn):
        pass

    async def setup(self):
        pass


async def test_postgres_checkpoint_on_its_own_dsn_retries_by_its_own_namespace(monkeypatch):
    monkeypatch.setenv("PG_RETRY_ATTEMPTS", "5")
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_PG_RETRY_ATTEMPTS", "2")
    install_fake_named_pool(monkeypatch)
    attempts = install_refusing_probe(monkeypatch, 2)
    saver_mod: Any = types.ModuleType("langgraph.checkpoint.postgres.aio")
    saver_mod.AsyncPostgresSaver = _FakePostgresSaver
    monkeypatch.setitem(sys.modules, "langgraph.checkpoint.postgres.aio", saver_mod)

    _resource, closer = await cp.create_checkpoint_resource("postgres", "postgresql://u:p@own/db")
    assert attempts == ["postgresql://u:p@own/db"] * 3
    await closer()


async def test_postgres_checkpoint_on_its_own_dsn_tries_once_with_no_options(monkeypatch):
    import psycopg

    monkeypatch.setenv("PG_RETRY_ATTEMPTS", "5")
    install_fake_named_pool(monkeypatch)
    attempts = install_refusing_probe(monkeypatch, 1)
    saver_mod: Any = types.ModuleType("langgraph.checkpoint.postgres.aio")
    saver_mod.AsyncPostgresSaver = _FakePostgresSaver
    monkeypatch.setitem(sys.modules, "langgraph.checkpoint.postgres.aio", saver_mod)

    with pytest.raises(psycopg.OperationalError):
        await cp.create_checkpoint_resource("postgres", "postgresql://u:p@own/db")
    assert len(attempts) == 1


async def test_a_saver_with_its_own_waiting_shares_the_stores_clients(monkeypatch):
    built = []

    class _FakeSaver:
        def __init__(self, *, redis_client, search_client, ttl=None):
            built.append((redis_client, search_client, ttl))

        async def asetup(self):
            pass

    _use_fake_redis_saver(monkeypatch, _FakeSaver)
    client, search_client = object(), object()
    handle = redis_store_mod.RedisHandle(cast("Any", object()), cast("Any", client), cast("Any", search_client))
    resource = cp.CheckpointResource("redis", handle, ledger=cast("Any", object()), values=cast("Any", object()))
    _view, values = await checkpoint_provider("redis").saver_with_waiting(resource, 2)
    assert built == [(client, search_client, {"default_ttl": 2, "refresh_on_read": False})]
    # The view's values carry its own waiting over the same key space.
    assert isinstance(values, redis_store_mod.RedisCheckpointValueStore)
    assert values._ttl == 120
    assert values._client is client


@pytest.mark.parametrize(("refusals", "set_up"), [(1, True), (2, True), (3, False)])
async def test_redis_setup_is_begun_again_once_per_index_another_process_created(monkeypatch, refusals, set_up):
    attempts = []

    class _FakeSaver:
        def __init__(self, *, redis_client, search_client, ttl=None):
            pass

        async def asetup(self):
            attempts.append(self)
            if len(attempts) <= refusals:
                raise RuntimeError("Index already exists")

        async def __aexit__(self, *exc):
            pass

    _use_fake_redis_saver(monkeypatch, _FakeSaver)

    if set_up:
        resource, _ = await cp.create_checkpoint_resource("redis", "redis://h/0")
        assert attempts == [resource.handle.saver] * (refusals + 1)
    else:
        with pytest.raises(RuntimeError, match="already exists"):
            await cp.create_checkpoint_resource("redis", "redis://h/0")
        assert len(attempts) == 3


async def test_redis_setup_reraises_other_errors(monkeypatch):
    closed = []

    class _FakeSaver:
        def __init__(self, *, redis_client, search_client, ttl=None):
            pass

        async def asetup(self):
            raise RuntimeError("connection refused")

        async def __aexit__(self, *exc):
            closed.append(True)

    _use_fake_redis_saver(monkeypatch, _FakeSaver)

    with pytest.raises(RuntimeError, match="connection refused"):
        await cp.create_checkpoint_resource("redis", "redis://h/0")
    # A non-benign setup failure tears down the saver we opened, not a leak.
    assert closed == [True]


# --------------------------------------------------------------------------- #
# redis client injection + ownership
# --------------------------------------------------------------------------- #
async def test_redis_saver_is_handed_clients_built_from_the_resolved_url(monkeypatch):
    # The kit resolves the URL and injects the CLIENTS. Nothing downstream is left
    # to re-resolve a connection from the bare ``REDIS_URL`` env var, which is
    # absent here — only the conn string names the target.
    captured: dict[str, Any] = {}

    class _FakeSaver:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def asetup(self):
            pass

        async def __aexit__(self, *exc):
            pass

    _use_fake_redis_saver(monkeypatch, _FakeSaver)

    assert "REDIS_URL" not in os.environ
    await cp.create_checkpoint_resource("redis", "rediss://user:pw@vault:6380/3")

    # Clients, never a URL — and no ``connection_args``, which the saver reads
    # only while building a client of its own.
    assert set(captured) == {"redis_client", "search_client", "ttl"}
    from redis.asyncio import Redis as AsyncRedis
    from redis.asyncio.connection import SSLConnection

    for client in (captured["redis_client"], captured["search_client"]):
        assert isinstance(client, AsyncRedis)
        assert client_target(client) == "vault:6380/3"
        # The WHOLE url survives the hand-off, not just the endpoint: ``rediss://``
        # selects a TLS connection class (the plain TCP one is not an ``SSLConnection``)
        # and the credentials ride along with it.
        pool = client.connection_pool
        assert issubclass(pool.connection_class, SSLConnection)
        assert pool.connection_kwargs["username"] == "user"
        assert pool.connection_kwargs["password"] == "pw"
    # The searches alone are read on RESP3.
    search_kwargs = dict(captured["search_client"].connection_pool.connection_kwargs)
    assert search_kwargs.pop("protocol") == 3
    assert search_kwargs.keys() == captured["redis_client"].connection_pool.connection_kwargs.keys()


async def test_real_redis_saver_never_closes_an_injected_client():
    # The upstream contract the kit's ownership rests on: handed a client, the
    # saver is not its owner and its teardown leaves it open — so the kit must
    # close it, and closing it is not a double-close. Construction and teardown
    # of a non-owning saver do no I/O, so no live Redis is needed.
    from redis.asyncio import Redis as AsyncRedis

    closes = []
    client = AsyncRedis.from_url("redis://127.0.0.1:6379/0")

    async def _spy_aclose(*args: Any, **kwargs: Any) -> None:
        closes.append(True)

    client.aclose = _spy_aclose  # type: ignore[method-assign]

    saver = redis_saver_mod.AsyncRedisSaver(redis_client=client, ttl=None)
    await saver.__aexit__(None, None, None)
    assert closes == []


async def test_redis_closer_closes_each_injected_client_exactly_once(monkeypatch):
    built = install_spy_client(monkeypatch)
    exits = []

    class _FakeSaver:
        def __init__(self, *, redis_client, search_client, ttl=None):
            pass

        async def asetup(self):
            pass

        async def __aexit__(self, *exc):
            exits.append(True)

    _use_fake_redis_saver(monkeypatch, _FakeSaver)

    _resource, closer = await cp.create_checkpoint_resource("redis", "redis://h/0")
    assert [client.closes for client in built] == [0, 0]  # nothing closes the live resource

    await closer()
    # One cleanup path: the saver's teardown runs, then the kit closes the clients
    # it built — once, never twice.
    assert exits == [True]
    assert [client.closes for client in built] == [1, 1]


async def test_redis_setup_failure_closes_the_injected_clients(monkeypatch):
    built = install_spy_client(monkeypatch)

    class _FakeSaver:
        def __init__(self, *, redis_client, search_client, ttl=None):
            pass

        async def asetup(self):
            raise RuntimeError("connection refused")

        async def __aexit__(self, *exc):
            pass

    _use_fake_redis_saver(monkeypatch, _FakeSaver)

    with pytest.raises(RuntimeError, match="connection refused"):
        await cp.create_checkpoint_resource("redis", "redis://h/0")
    # No cleanup fn is returned on this path, so the clients the kit built must be
    # closed here or they leak.
    assert [client.closes for client in built] == [1, 1]


async def test_redis_clients_close_even_when_saver_teardown_raises(monkeypatch):
    built = install_spy_client(monkeypatch)

    class _FakeSaver:
        def __init__(self, *, redis_client, search_client, ttl=None):
            pass

        async def asetup(self):
            pass

        async def __aexit__(self, *exc):
            raise RuntimeError("teardown blew up")

    _use_fake_redis_saver(monkeypatch, _FakeSaver)

    _resource, closer = await cp.create_checkpoint_resource("redis", "redis://h/0")
    with pytest.raises(RuntimeError, match="teardown blew up"):
        await closer()
    assert [client.closes for client in built] == [1, 1]


async def test_the_redis_client_closes_even_when_the_search_clients_close_raises(monkeypatch):
    built = install_spy_client(monkeypatch)
    _install_fake_redis_saver(monkeypatch)
    _resource, closer = await cp.create_checkpoint_resource("redis", "redis://h/0")
    client, search_client = built

    async def _raises() -> None:
        raise RuntimeError("the search client's close blew up")

    monkeypatch.setattr(search_client, "aclose", _raises)
    with pytest.raises(RuntimeError, match="the search client's close blew up"):
        await closer()
    assert client.closes == 1


def _install_fake_redis_saver(monkeypatch) -> dict[str, Any]:
    """Install a fake ``AsyncRedisSaver`` that records the ``ttl`` it was built with."""
    captured: dict[str, Any] = {}

    class _FakeSaver:
        def __init__(self, *, redis_client, search_client, ttl=None):
            captured["ttl"] = ttl

        async def asetup(self):
            pass

        async def __aexit__(self, *exc):
            pass

    _use_fake_redis_saver(monkeypatch, _FakeSaver)
    return captured


async def test_redis_ttl_is_the_waiting_retention_set_at_write(monkeypatch):
    # Every key a write stamps carries the waiting retention; a read never re-arms it.
    from tai42_kit.settings import reset_all_settings

    captured = _install_fake_redis_saver(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_RETENTION_WAITING_MINUTES", "2880")
    reset_all_settings()
    try:
        await cp.create_checkpoint_resource("redis", "redis://h/0")
    finally:
        reset_all_settings()
    assert captured["ttl"] == {"default_ttl": 2880, "refresh_on_read": False}


async def test_redis_ttl_default_is_seven_days(monkeypatch):
    from tai42_kit.settings import reset_all_settings

    captured = _install_fake_redis_saver(monkeypatch)
    reset_all_settings()
    try:
        await cp.create_checkpoint_resource("redis", "redis://h/0")
    finally:
        reset_all_settings()
    assert captured["ttl"] == {"default_ttl": 10080, "refresh_on_read": False}


async def test_sqlite_resource_builds_and_closes(monkeypatch):
    closed = []

    class _FakeConn:
        async def close(self):
            closed.append(True)

    class _FakeSaver:
        def __init__(self, conn):
            self.conn = conn

        async def setup(self):
            pass

    aiosqlite_mod: Any = types.ModuleType("aiosqlite")

    async def _connect(path):
        return _FakeConn()

    aiosqlite_mod.connect = _connect
    saver_mod: Any = types.ModuleType("langgraph.checkpoint.sqlite.aio")
    saver_mod.AsyncSqliteSaver = _FakeSaver
    monkeypatch.setitem(sys.modules, "aiosqlite", aiosqlite_mod)
    monkeypatch.setitem(sys.modules, "langgraph.checkpoint.sqlite.aio", saver_mod)

    resource, closer = await cp.create_checkpoint_resource("sqlite", "/tmp/x.db")
    assert isinstance(resource.handle.conn, _FakeConn)
    assert isinstance(resource.ledger, sqlite_store_mod.SqliteFinishedThreadLedger)
    assert isinstance(resource.values, sqlite_store_mod.SqliteCheckpointValueStore)
    await closer()
    assert closed == [True]


async def test_postgres_resource_builds_and_closes(monkeypatch):
    captured_pool_kwargs, closed = install_fake_named_pool(monkeypatch)

    class _FakeSaver:
        def __init__(self, conn):
            pass

        async def setup(self):
            pass

    saver_mod: Any = types.ModuleType("langgraph.checkpoint.postgres.aio")
    saver_mod.AsyncPostgresSaver = _FakeSaver
    monkeypatch.setitem(sys.modules, "langgraph.checkpoint.postgres.aio", saver_mod)

    resource, closer = await cp.create_checkpoint_resource("postgres", "postgresql://u@h/db")
    # The saver's required connection kwargs are handed to the pool.
    from psycopg.rows import dict_row

    assert captured_pool_kwargs["kwargs"] == {"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}
    # An explicit DSN gets the kit's explicit-DSN pool sizes.
    assert captured_pool_kwargs["min_size"] == 1
    assert captured_pool_kwargs["max_size"] == 20
    assert isinstance(resource.ledger, postgres_store_mod.PostgresFinishedThreadLedger)
    assert isinstance(resource.values, postgres_store_mod.PostgresCheckpointValueStore)
    # Named for the checkpoint role, and its fill is awaited here rather than in
    # background workers.
    assert captured_pool_kwargs["name"] == "postgres@h/db:checkpoint"
    assert captured_pool_kwargs["open_wait"] is True
    await closer()
    assert closed == [True]


async def test_sqlite_resource_closes_conn_on_setup_failure(monkeypatch):
    # setup() failing must not leak the connection opened just before it: no
    # cleanup fn is returned on this path, so the branch closes it itself.
    closed = []

    class _FakeConn:
        async def close(self):
            closed.append(True)

    class _FakeSaver:
        def __init__(self, conn):
            pass

        async def setup(self):
            raise RuntimeError("setup boom")

    aiosqlite_mod: Any = types.ModuleType("aiosqlite")

    async def _connect(path):
        return _FakeConn()

    aiosqlite_mod.connect = _connect
    saver_mod: Any = types.ModuleType("langgraph.checkpoint.sqlite.aio")
    saver_mod.AsyncSqliteSaver = _FakeSaver
    monkeypatch.setitem(sys.modules, "aiosqlite", aiosqlite_mod)
    monkeypatch.setitem(sys.modules, "langgraph.checkpoint.sqlite.aio", saver_mod)

    with pytest.raises(RuntimeError, match="setup boom"):
        await cp.create_checkpoint_resource("sqlite", "/tmp/x.db")
    assert closed == [True]


async def test_postgres_resource_closes_pool_on_setup_failure(monkeypatch):
    # setup() failing must not leak the opened pool: no cleanup fn is returned on this
    # path, so the branch closes the pool itself.
    _captured, closed = install_fake_named_pool(monkeypatch)

    class _FakeSaver:
        def __init__(self, conn):
            pass

        async def setup(self):
            raise RuntimeError("setup boom")

    saver_mod: Any = types.ModuleType("langgraph.checkpoint.postgres.aio")
    saver_mod.AsyncPostgresSaver = _FakeSaver
    monkeypatch.setitem(sys.modules, "langgraph.checkpoint.postgres.aio", saver_mod)

    with pytest.raises(RuntimeError, match="setup boom"):
        await cp.create_checkpoint_resource("postgres", "postgresql://u@h/db")
    assert closed == [True]


# --------------------------------------------------------------------------- #
# get_saver_from_resource: the registration's saver, guarded and wrapped
# --------------------------------------------------------------------------- #
class _FakeSaver:
    """A stand-in saver carrying the ``serde`` the serialization guard wraps."""

    def __init__(self, resource=None):
        self.resource = resource
        self.serde = object()


class _Values:
    async def held_digests(self, thread_id):
        return set()


def _resource(provider, handle):
    return cp.CheckpointResource(provider, handle, ledger=cast("Any", object()), values=cast("Any", _Values()))


def _shared(out: Any) -> Any:
    """The shared-values saver a built saver times: the timing saver is outermost, the shared values inside it."""
    from tai42_kit.llm.checkpoint.shared_values import SharedValuesSaver
    from tai42_kit.llm.checkpoint.timing import TimedSaver

    assert isinstance(out, TimedSaver)
    assert isinstance(out.inner, SharedValuesSaver)
    return out.inner


def test_every_store_hands_a_graph_its_saver_guarded_wrapped_and_timed():
    memory_saver = _FakeSaver()
    resource = _resource("memory", memory_saver)
    out: Any = cp.get_saver_from_resource("memory", resource)
    shared = _shared(out)
    assert out.provider == "memory"
    assert shared.inner is memory_saver
    assert shared.values is resource.values
    assert shared.registration is checkpoint_provider("memory")
    assert isinstance(memory_saver.serde, cp._GuardedSerializer)
    assert out.serde is memory_saver.serde


def test_the_redis_store_hands_its_own_saver_with_the_faithful_codec():
    from tai42_kit.llm.checkpoint.codec import FaithfulRedisSerializer
    from tai42_kit.llm.checkpoint.redis_codec import RedisFaithfulCodec

    saver = _FakeSaver()
    out: Any = cp.get_saver_from_resource(
        "redis",
        _resource(
            "redis", redis_store_mod.RedisHandle(cast("Any", saver), cast("Any", object()), cast("Any", object()))
        ),
    )
    assert _shared(out).inner is saver
    serde: Any = saver.serde
    assert isinstance(serde._inner, FaithfulRedisSerializer)
    assert isinstance(serde._codec, RedisFaithfulCodec)


def test_the_sqlite_store_builds_its_saver_on_the_connection(monkeypatch):
    saver_mod: Any = types.ModuleType("langgraph.checkpoint.sqlite.aio")
    saver_mod.AsyncSqliteSaver = _FakeSaver
    monkeypatch.setitem(sys.modules, "langgraph.checkpoint.sqlite.aio", saver_mod)
    out: Any = cp.get_saver_from_resource("sqlite", _resource("sqlite", sqlite_store_mod.SqliteHandle("conn")))
    assert isinstance(_shared(out).inner, _FakeSaver)
    assert _shared(out).inner.resource == "conn"
    # The saver the graph checkpoints through has its serializer guarded, with no codec.
    assert isinstance(out.serde, cp._GuardedSerializer)
    assert out.serde._codec is None


async def test_the_postgres_store_builds_the_library_saver_with_the_blob_codec():
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    from tai42_kit.llm.checkpoint.envelope import BlobCompressCodec

    out: Any = cp.get_saver_from_resource("postgres", _resource("postgres", "pool"))
    assert type(_shared(out).inner) is AsyncPostgresSaver
    assert _shared(out).inner.conn == "pool"
    assert isinstance(out.serde, cp._GuardedSerializer)
    assert isinstance(out.serde._codec, BlobCompressCodec)


@pytest.fixture
def shared_values_switch(monkeypatch):
    """Set ``LLM_PROVIDER_CHECKPOINT_SHARED_VALUES`` (``None`` leaves it unset) and read the settings afresh."""
    from tai42_kit.settings import reset_all_settings

    def set_switch(value):
        if value is None:
            monkeypatch.delenv("LLM_PROVIDER_CHECKPOINT_SHARED_VALUES", raising=False)
        else:
            monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_SHARED_VALUES", value)
        reset_all_settings()

    yield set_switch
    reset_all_settings()


@pytest.mark.parametrize(
    ("provider", "switch", "expected"),
    [
        ("memory", None, None),
        ("memory", "true", 65536),
        ("postgres", None, None),
        ("postgres", "true", 65536),
        ("redis", None, 65536),
        ("redis", "false", None),
        ("sqlite", None, 65536),
        ("sqlite", "false", None),
    ],
)
async def test_the_saver_is_built_with_the_resolved_threshold(
    shared_values_switch, monkeypatch, provider, switch, expected
):
    saver_mod: Any = types.ModuleType("langgraph.checkpoint.sqlite.aio")
    saver_mod.AsyncSqliteSaver = _FakeSaver
    monkeypatch.setitem(sys.modules, "langgraph.checkpoint.sqlite.aio", saver_mod)
    shared_values_switch(switch)
    handle: Any = _FakeSaver()
    if provider == "redis":
        handle = redis_store_mod.RedisHandle(handle, cast("Any", object()), cast("Any", object()))
    elif provider == "postgres":
        handle = "pool"
    elif provider == "sqlite":
        handle = sqlite_store_mod.SqliteHandle("conn")
    out: Any = cp.get_saver_from_resource(provider, _resource(provider, handle))
    assert _shared(out).threshold == expected


def test_get_saver_unknown_provider_raises():
    from tai42_kit.llm.checkpoint.providers import UnknownCheckpointProviderError

    with pytest.raises(UnknownCheckpointProviderError, match="Unsupported checkpoint provider: 'bogus'"):
        cp.get_saver_from_resource("bogus", _resource("bogus", object()))


def test_get_saver_refuses_a_resource_of_another_provider():
    with pytest.raises(ValueError, match="of provider 'memory' cannot serve provider 'redis'"):
        cp.get_saver_from_resource("redis", _resource("memory", _FakeSaver()))


async def test_a_store_that_opens_a_resource_of_another_name_is_refused_and_closed(monkeypatch):
    closed = []
    registration = checkpoint_provider("memory")
    real_open = registration.open

    async def _misnamed(conn_string):
        resource, _close = await real_open(conn_string)

        async def close():
            closed.append(True)

        return cp.CheckpointResource("other", resource.handle, resource.ledger, resource.values), close

    monkeypatch.setattr(registration, "open", _misnamed)
    with pytest.raises(ValueError, match="of provider 'other' cannot serve provider 'memory'"):
        await cp.create_checkpoint_resource("memory")
    assert closed == [True]


# --------------------------------------------------------------------------- #
# Serialization guard — msgpack encode failure becomes a loud typed error
# --------------------------------------------------------------------------- #
# ormsgpack encodes an integer natively only within [-2**63, 2**64-1]; an integer
# past that has no msgpack integer encoding and aborts the serializer. These are
# the checkpoint doors the schema-level int64 injection cannot reach — a plain
# tool-call argument and a tool result routed into graph state.
_OVERSIZED_INT = 2**64


def _guarded_memory_serde():
    from langgraph.checkpoint.memory import InMemorySaver

    return cp.get_saver_from_resource("memory", _resource("memory", InMemorySaver())).serde


def test_guard_tool_call_args_overflow_raises_typed_error_naming_path():
    # The plain tool-call-args door: an oversized integer buried in a tool call's
    # args aborts msgpack; the guard names the exact path instead of crashing.
    serde = _guarded_memory_serde()
    value = {"messages": [{"tool_calls": [{"args": {"count": _OVERSIZED_INT}}]}]}
    with pytest.raises(CheckpointSerializationError) as excinfo:
        serde.dumps_typed(value)
    message = str(excinfo.value)
    assert "['messages'][0]['tool_calls'][0]['args']['count']" in message
    assert str(_OVERSIZED_INT) in message


def test_guard_tool_result_into_graph_state_overflow_raises_typed_error_naming_path():
    # The tool-result-into-graph-state door: an oversized integer inside a tool
    # result routed onto a graph-state channel aborts msgpack; the guard names it.
    serde = _guarded_memory_serde()
    value = {"graph_state": {"result": [0, {"total": -(2**63) - 1}]}}
    with pytest.raises(CheckpointSerializationError) as excinfo:
        serde.dumps_typed(value)
    assert "['graph_state']['result'][1]['total']" in str(excinfo.value)


def test_guard_passes_through_in_range_values():
    serde = _guarded_memory_serde()
    type_, _ = serde.dumps_typed({"n": 7, "edge_low": -(2**63), "edge_high": 2**64 - 1})
    assert type_ == "msgpack"


def test_guard_names_the_true_msgpack_culprit_not_the_uint64():
    # A payload carrying BOTH a valid uint64 (in [2**63, 2**64-1], which msgpack
    # encodes fine) and a > 2**64 value (the real encode failure) must name the
    # > 2**64 value — the reactive guard fires on msgpack's actual abort, so it
    # names the true culprit rather than the in-range uint64.
    serde = _guarded_memory_serde()
    value = {"uint": 2**64 - 1, "huge": 2**64}
    with pytest.raises(CheckpointSerializationError) as excinfo:
        serde.dumps_typed(value)
    message = str(excinfo.value)
    assert "['huge']" in message
    assert str(2**64) in message
    assert "['uint']" not in message


def test_guard_keeps_valid_uint64_values():
    # A tool payload may hold a valid uint64; a payload with only an
    # in-[2**63, 2**64-1] value encodes fine and does NOT raise at checkpoint.
    serde = _guarded_memory_serde()
    type_, _ = serde.dumps_typed({"result": {"total": 2**63}, "max": 2**64 - 1})
    assert type_ == "msgpack"


async def test_guarded_saver_write_raises_typed_error_naming_path():
    # A REAL checkpoint WRITE through the guarded saver (obtained via
    # get_saver_from_resource, not calling serde.dumps_typed directly) triggers the
    # guard for a > 2**64 channel value — proving the guard is wired into the saver
    # the graph checkpoints through, not just the serde in isolation.
    from langgraph.checkpoint.base import empty_checkpoint
    from langgraph.checkpoint.memory import InMemorySaver

    saver = cp.get_saver_from_resource("memory", _resource("memory", InMemorySaver()))
    checkpoint = empty_checkpoint()
    checkpoint["channel_values"] = {"payload": {"count": 2**64}}
    config: Any = {"configurable": {"thread_id": "t1", "checkpoint_ns": ""}}
    with pytest.raises(CheckpointSerializationError) as excinfo:
        await saver.aput(config, checkpoint, {}, {"payload": 1})
    message = str(excinfo.value)
    assert "['count']" in message
    assert str(2**64) in message


def test_guard_non_integer_encode_failure_still_raises_typed_error():
    # A value msgpack cannot encode for a reason other than integer overflow still
    # becomes the loud typed error — never a silent pickle fallback.
    serde = _guarded_memory_serde()
    with pytest.raises(CheckpointSerializationError, match="could not be msgpack-encoded"):
        serde.dumps_typed({"handle": object()})


def test_guard_is_idempotent():
    from langgraph.checkpoint.memory import InMemorySaver

    inner = InMemorySaver()
    once = cp.get_saver_from_resource("memory", _resource("memory", inner)).serde
    twice = cp.get_saver_from_resource("memory", _resource("memory", inner)).serde
    assert once is twice
    assert isinstance(twice, cp._GuardedSerializer)


def test_a_saver_built_outside_a_loop_refuses_its_sync_doors():
    from langgraph.checkpoint.base import empty_checkpoint
    from langgraph.checkpoint.memory import InMemorySaver

    saver = cp.get_saver_from_resource("memory", _resource("memory", InMemorySaver()))
    config: Any = {"configurable": {"thread_id": "t1", "checkpoint_ns": ""}}
    with pytest.raises(RuntimeError, match="built outside a running event loop"):
        saver.put(config, empty_checkpoint(), {}, {})
    with pytest.raises(RuntimeError, match="built outside a running event loop"):
        saver.get_tuple(config)


# --------------------------------------------------------------------------- #
# A compiled graph's msgpack allowlist reaches the saver the registry hands it
# --------------------------------------------------------------------------- #
@dataclass
class _Allowlisted:
    """A state value type a strict msgpack serializer reads back only when the graph allowlists it."""

    text: str


class _AllowlistedState(TypedDict):
    item: _Allowlisted


@pytest.mark.parametrize(("shared", "text"), [("false", "small"), ("true", "x" * 4096)], ids=["inline", "shared-value"])
async def test_a_strict_saver_reads_back_a_type_the_graph_allowlists(monkeypatch, shared, text):
    import langgraph._internal._serde as lg_serde
    import langgraph.checkpoint.serde._msgpack as lg_msgpack
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
    from langgraph.graph import END, START, StateGraph

    from tai42_kit.settings import reset_all_settings

    monkeypatch.setattr(lg_msgpack, "STRICT_MSGPACK_ENABLED", True)
    monkeypatch.setattr(lg_serde, "STRICT_MSGPACK_ENABLED", True)
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_SHARED_VALUES", shared)
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_SHARED_VALUE_BYTES", "1024")
    reset_all_settings()
    try:
        resource, closer = await cp.create_checkpoint_resource("memory")
        resource.handle.serde = JsonPlusSerializer()
        saver = cp.get_saver_from_resource("memory", resource)

        graph = StateGraph(_AllowlistedState)
        graph.add_node("write", lambda state: {"item": _Allowlisted(text)})
        graph.add_edge(START, "write")
        graph.add_edge("write", END)
        app = graph.compile(checkpointer=saver)
        config: Any = {"configurable": {"thread_id": "t1"}}
        await app.ainvoke({"item": _Allowlisted("start")}, config)

        assert (await app.aget_state(config)).values["item"] == _Allowlisted(text)
        await closer()
    finally:
        reset_all_settings()
