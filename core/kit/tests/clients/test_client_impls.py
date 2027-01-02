"""Concrete pooled-client impls: construction, the serializable pool key, close,
and the per-impl disconnection set. The network driver is always mocked — no
real Redis/Postgres/curl/MCP connection is opened.
"""

import asyncio
import json
import logging
from typing import cast

import httpx
import pytest
from pydantic import SecretStr
from pydantic_settings import SettingsConfigDict
from tai42_contract.errors import ClientConnectError, ClientDisconnectedError, ErrorKind, error_kind, is_transport_error

from tai42_kit.clients import client_ctx
from tai42_kit.clients.background_end import wait_for_background_ends
from tai42_kit.clients.impl import curl as curl_mod
from tai42_kit.clients.impl import http as http_mod
from tai42_kit.clients.impl import mcp as mcp_mod
from tai42_kit.clients.impl import mcp_lost_request as lost_mod
from tai42_kit.clients.impl import postgres as pg_mod
from tai42_kit.clients.impl import redis as redis_mod
from tai42_kit.clients.settings import PostgresConnectionSettings, RedisConnectionSettings
from tai42_kit.settings import NotConfiguredError
from tai42_kit.settings.cache_registry import reset_all_settings
from tai42_kit.time_testing import park_until, poll_until

from ._postgres_probe import FakeProbe


@pytest.mark.parametrize(
    ("client", "kwargs", "per_scope"),
    [
        (http_mod.HttpxClient(), {}, True),
        (redis_mod.SyncRedisClient(), {"url": "redis://h:6379/0"}, False),
        (redis_mod.RedisClient(), {"url": "redis://h:6379/0"}, False),
        (pg_mod.PostgresClient(), {"dsn": "postgresql://h/d"}, False),
        (curl_mod.CurlClient(), {}, False),
        (mcp_mod.FastMCPClient(), {"config": {"title": "srv", "config": {"url": "http://h/mcp", "uds": None}}}, True),
        (mcp_mod.FastMCPClient(), {"config": {"title": "srv", "config": {"command": "server"}}}, False),
        (mcp_mod.FastMCPClient(), {"config": {"title": "srv", "config": {"uds": "/run/srv.sock"}}}, False),
    ],
    ids=["httpx", "redis-sync", "redis", "postgres", "curl", "mcp-url", "mcp-command", "mcp-uds"],
)
def test_only_a_client_whose_connections_follow_the_caller_is_leased_per_scope(client, kwargs, per_scope):
    assert client._per_scope(**kwargs) is per_scope


# ---------------------------------------------------------------------------
# httpx client (core dep — always runs)
# ---------------------------------------------------------------------------
async def test_httpx_create_applies_limits_and_timeout(monkeypatch):
    captured = {}

    class _FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(http_mod.httpx, "AsyncClient", _FakeClient)
    await http_mod.HttpxClient()._create(
        timeout=12.0, max_connections=5, max_keepalive_connections=2, keepalive_expiry=30.0
    )
    # Ambient proxy env is ignored, and the limit kwargs flow into httpx.Limits.
    assert captured["trust_env"] is False
    assert captured["limits"].max_connections == 5
    assert captured["limits"].max_keepalive_connections == 2
    # timeout present -> wrapped in an httpx.Timeout.
    assert isinstance(captured["timeout"], http_mod.httpx.Timeout)


async def test_httpx_create_defaults_without_optional_kwargs(monkeypatch):
    captured = {}

    class _FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(http_mod.httpx, "AsyncClient", _FakeClient)
    await http_mod.HttpxClient()._create()
    assert captured["trust_env"] is False
    # No timeout kwarg -> httpx default kept (key absent).
    assert "timeout" not in captured


async def test_httpx_create_rejects_unknown_kwarg():
    # An unknown connection kwarg is a typo that would split the pool key into a
    # separate mis-configured client — reject it loudly instead.
    with pytest.raises(ValueError, match="unknown connection kwarg"):
        await http_mod.HttpxClient()._create(timeout=1.0, bogus=1)


async def test_httpx_close_calls_aclose(monkeypatch):
    closed = []

    class _FakeClient:
        async def aclose(self):
            closed.append(True)

    # The fake only implements aclose(), the single method _close() invokes.
    await http_mod.HttpxClient()._close(cast(httpx.AsyncClient, _FakeClient()))
    assert closed == [True]


# ---------------------------------------------------------------------------
# Redis client (extra `redis`)
# ---------------------------------------------------------------------------
def test_redis_validate_url_errors():
    with pytest.raises(KeyError):
        redis_mod._validate_url({})
    # An empty URL is an unconfigured connection: the named error tells the
    # operator which env var to set (defaulting to the unprefixed base name).
    with pytest.raises(
        NotConfiguredError, match=r"Redis connection is not configured: set REDIS_URL \(or TAI_DEFAULT_REDIS_URL\)\."
    ):
        redis_mod._validate_url({"url": ""})
    with pytest.raises(TypeError):
        redis_mod._validate_url({"url": 123})


def test_redis_validate_url_names_the_store_env_prefix():
    # env_prefix rides in the kwargs so a store-specific missing URL names its own var.
    with pytest.raises(NotConfiguredError, match=r"set CHANNEL_TELEGRAM_REDIS_URL \(or TAI_DEFAULT_REDIS_URL\)\."):
        redis_mod._validate_url({"url": "", "env_prefix": "CHANNEL_TELEGRAM_"})


async def test_redis_create_rejects_unknown_kwarg():
    with pytest.raises(ValueError, match="unknown connection kwarg"):
        await redis_mod.RedisClient()._create(url="redis://localhost:6379/0", bogus=1)


async def test_redis_async_create_builds_through_the_kit_client_builder(monkeypatch):
    captured = {}

    class _FakeAsyncRedis:
        async def initialize(self):
            return self

    def _from_url(**kwargs):
        captured.update(kwargs)
        return _FakeAsyncRedis()

    monkeypatch.setattr(redis_mod, "async_redis_from_url", _from_url)
    client = await redis_mod.RedisClient()._create(url="redis://localhost:6379/0", retry_attempts=0)
    assert isinstance(client, _FakeAsyncRedis)
    assert captured["url"] == "redis://localhost:6379/0"


async def test_redis_create_accepts_socket_connect_timeout(monkeypatch):
    # The kwarg is in _ALLOWED_KWARGS, so it is not rejected and flows through to
    # the client builder (which forwards it to the connection natively).
    assert "socket_connect_timeout" in redis_mod._ALLOWED_KWARGS
    captured = {}

    class _FakeAsyncRedis:
        async def initialize(self):
            return self

    def _from_url(**kwargs):
        captured.update(kwargs)
        return _FakeAsyncRedis()

    monkeypatch.setattr(redis_mod, "async_redis_from_url", _from_url)
    await redis_mod.RedisClient()._create(url="redis://localhost:6379/0", socket_connect_timeout=2.5)
    assert captured["socket_connect_timeout"] == 2.5


async def test_redis_async_close_calls_aclose():
    closed = []

    class _C:
        async def aclose(self):
            closed.append(True)

    # The fake only implements aclose(), the single method _close() invokes.
    await redis_mod.RedisClient()._close(cast(redis_mod.KitAsyncRedis, _C()))
    assert closed == [True]


async def test_redis_sync_create_and_close(monkeypatch):

    class _FakeSyncRedis:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    monkeypatch.setattr(redis_mod.KitSyncRedis, "from_url", staticmethod(lambda **kw: _FakeSyncRedis()))
    client = await redis_mod.SyncRedisClient()._create(url="redis://localhost:6379/0")
    await redis_mod.SyncRedisClient()._close(client)
    # from_url is patched to yield the fake, so the returned client is one.
    assert cast(_FakeSyncRedis, client).closed is True


def test_redis_disconnection_exceptions():
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError

    assert set(redis_mod.RedisClient()._disconnection_exceptions()) == {RedisConnectionError, RedisTimeoutError}
    assert set(redis_mod.SyncRedisClient()._disconnection_exceptions()) == {RedisConnectionError, RedisTimeoutError}


def test_redis_pool_key_from_settings_is_serializable():
    s = RedisConnectionSettings(
        redis_url="redis://h:6379/0", retry_attempts=2, socket_timeout=5.0, retry_on_timeout=True
    )
    kw = s.client_kwargs()
    # retry_attempts travels as a plain int (a Retry object would break the key).
    assert kw["retry_attempts"] == 2
    assert kw["socket_timeout"] == 5.0
    assert kw["retry_on_timeout"] is True
    _, connection = redis_mod.RedisClient().pool_key(**kw)
    assert json.loads(connection) == {name: value for name, value in kw.items() if name != "env_prefix"}


def test_redis_pool_identity_is_the_full_connection_configuration():
    # The pool identity is the whole connection configuration: URL, decode mode,
    # max_connections, the socket timeouts and the retry options. A caller that differs
    # in any of these keys a different pool; an identical configuration shares one. This
    # holds for both the async and the sync client.

    class StoreA(RedisConnectionSettings):
        model_config = SettingsConfigDict(env_prefix="STORE_A_")

    class StoreB(RedisConnectionSettings):
        model_config = SettingsConfigDict(env_prefix="STORE_B_")

    small = StoreA(redis_url="redis://h:6379/0", redis_max_connections=5).client_kwargs()
    large = StoreB(redis_url="redis://h:6379/0", redis_max_connections=50).client_kwargs()
    assert small["max_connections"] != large["max_connections"]  # a connection option really differs
    for client_cls in (redis_mod.RedisClient, redis_mod.SyncRedisClient):
        client = client_cls()
        # A differing max_connections is a different client.
        assert client.pool_key(**small) != client.pool_key(**large)
        # An identical configuration shares one pooled client.
        same = StoreB(redis_url="redis://h:6379/0", redis_max_connections=5).client_kwargs()
        assert client.pool_key(**small) == client.pool_key(**same)
        # A differing socket timeout is a different client.
        blocking = StoreA(redis_url="redis://h:6379/0", redis_max_connections=5).client_kwargs()
        blocking["socket_timeout"] = 5.0
        assert client.pool_key(**small) != client.pool_key(**blocking)
        # A different URL or decode mode still keys to a different pool.
        other = StoreA(redis_url="redis://other:6379/0", redis_max_connections=5).client_kwargs()
        assert client.pool_key(**small) != client.pool_key(**other)
        decoded_off = StoreA(
            redis_url="redis://h:6379/0", redis_max_connections=5, decode_responses=False
        ).client_kwargs()
        assert client.pool_key(**small) != client.pool_key(**decoded_off)


def test_redis_env_prefix_alone_never_splits_a_pool():
    # env_prefix is a message-only passenger: two components with different namespaces but
    # the same connection configuration share ONE pooled client (equal key). A Redis
    # client carries no build options, so the pool's conflict guard can never fire for it.
    # This holds for both the async and the sync client.

    class StoreA(RedisConnectionSettings):
        model_config = SettingsConfigDict(env_prefix="STORE_A_")

    class StoreB(RedisConnectionSettings):
        model_config = SettingsConfigDict(env_prefix="STORE_B_")

    a = StoreA(redis_url="redis://h:6379/0", redis_max_connections=5).client_kwargs()
    b = StoreB(redis_url="redis://h:6379/0", redis_max_connections=5).client_kwargs()
    assert a["env_prefix"] != b["env_prefix"]  # the namespaces really differ
    for client_cls in (redis_mod.RedisClient, redis_mod.SyncRedisClient):
        client = client_cls()
        assert client.pool_key(**a) == client.pool_key(**b)  # same pool despite the differing prefix
        assert client._build_options(**a) == {}  # no build options -> nothing for the guard to compare
        assert client._build_options(**b) == {}


async def test_redis_async_distinct_configurations_get_distinct_pooled_clients(monkeypatch):
    # End to end through current(): two callers on one URL with different max_connections
    # (or socket timeouts) each get their own pooled client; an identical configuration
    # shares one; env_prefix alone never splits a pool.
    from tai42_kit.loop_bound import release_loop_bound_resources

    class _FakeAsyncRedis:
        def __init__(self, kwargs):
            self.kwargs = kwargs

        async def initialize(self):
            return self

        async def aclose(self):
            pass

    monkeypatch.setattr(redis_mod, "async_redis_from_url", lambda **kw: _FakeAsyncRedis(kw))
    url = "redis://h:6379/0"
    client = redis_mod.RedisClient()
    try:
        async with (
            client.current(url=url, max_connections=5) as small,
            client.current(url=url, max_connections=50) as large,
            client.current(url=url, max_connections=5, socket_timeout=5.0) as blocking,
            client.current(url=url, max_connections=5, env_prefix="STORE_A_") as prefixed_a,
            client.current(url=url, max_connections=5, env_prefix="STORE_B_") as prefixed_b,
        ):
            assert small is not large  # a different max_connections is a distinct pool
            assert small is not blocking  # a socket timeout is a distinct pool
            assert prefixed_a is prefixed_b  # env_prefix alone shares one pool
            assert small is prefixed_a  # the identical configuration is the same pooled client
    finally:
        await release_loop_bound_resources()


async def test_redis_sync_distinct_configurations_get_distinct_pooled_clients(monkeypatch):
    # The sync client pools by the same full-configuration identity as its async peer.
    from tai42_kit.loop_bound import release_loop_bound_resources

    class _FakeSyncRedis:
        def __init__(self, kwargs):
            self.kwargs = kwargs

        def close(self):
            pass

    monkeypatch.setattr(redis_mod.KitSyncRedis, "from_url", staticmethod(lambda **kw: _FakeSyncRedis(kw)))
    url = "redis://h:6379/0"
    client = redis_mod.SyncRedisClient()
    try:
        async with (
            client.current(url=url, max_connections=5) as small,
            client.current(url=url, max_connections=50) as large,
            client.current(url=url, max_connections=5, socket_timeout=5.0) as blocking,
            client.current(url=url, max_connections=5, env_prefix="STORE_A_") as prefixed_a,
            client.current(url=url, max_connections=5, env_prefix="STORE_B_") as prefixed_b,
        ):
            assert small is not large  # a different max_connections is a distinct pool
            assert small is not blocking  # a socket timeout is a distinct pool
            assert prefixed_a is prefixed_b  # env_prefix alone shares one pool
            assert small is prefixed_a  # the identical configuration is the same pooled client
    finally:
        await release_loop_bound_resources()


# ---------------------------------------------------------------------------
# FastMCP client (fastmcp is a core dep — always runs)
# ---------------------------------------------------------------------------
async def test_mcp_create_requires_config():
    with pytest.raises(KeyError, match="config"):
        await mcp_mod.FastMCPClient()._create()


async def test_mcp_create_rejects_non_dict_config():
    with pytest.raises(TypeError, match="must be a non-empty dict"):
        await mcp_mod.FastMCPClient()._create(config=None)
    with pytest.raises(TypeError, match="must be a non-empty dict"):
        await mcp_mod.FastMCPClient()._create(config="not-a-dict")


async def test_mcp_create_rejects_unknown_kwarg():
    with pytest.raises(ValueError, match="unknown connection kwarg"):
        await mcp_mod.FastMCPClient()._create(config={"url": "http://h/mcp"}, bogus=1)


class _FakeMCPTransport:
    """A transport that notes its close, then raises ``failure`` where it has one."""

    def __init__(self, failure: Exception | None = None):
        self.closed = False
        self._failure = failure

    async def close(self):
        self.closed = True
        if self._failure is not None:
            raise self._failure


class _FakeMCPClient:
    """A client that connects at once and leaves its session cleanly; a test overrides what differs."""

    def __init__(self, transport, name="srv"):
        self.transport = transport
        self.name = name
        self.connected = False

    def is_connected(self):
        return self.connected

    async def __aenter__(self):
        self.connected = True
        return self

    async def __aexit__(self, *a):
        self.connected = False


def _fake_mcp(monkeypatch, client_cls, transport):
    monkeypatch.setattr(mcp_mod, "Client", client_cls)
    monkeypatch.setattr(mcp_mod, "get_mcp_transport", lambda cfg, uds_protocol: transport)


async def test_mcp_create_builds_client_from_transport(monkeypatch):
    captured = {}
    transport = _FakeMCPTransport()

    def _transport(cfg, uds_protocol):
        captured["uds_protocol"] = uds_protocol
        return transport

    monkeypatch.setattr(mcp_mod, "Client", _FakeMCPClient)
    monkeypatch.setattr(mcp_mod, "get_mcp_transport", _transport)

    client = await mcp_mod.FastMCPClient()._create(
        config={"title": "srv", "config": {"url": "http://h/mcp"}}, uds_protocol="sse"
    )
    assert client.is_connected()
    assert client.transport is transport
    assert client.name == "srv"
    assert captured["uds_protocol"] == "sse"
    await wait_for_background_ends()
    assert transport.closed is False
    await mcp_mod.FastMCPClient()._close(client)
    assert not client.is_connected()
    await wait_for_background_ends()
    assert transport.closed is True


class _RefusedClient(_FakeMCPClient):
    """A client whose session's exit raises the refusal the session met."""

    async def __aexit__(self, *a):
        raise RuntimeError("refused at https://h/mcp?key=k")


async def test_mcp_close_raises_the_exit_failure_of_a_connected_session_and_closes_its_transport():
    client = _RefusedClient(_FakeMCPTransport())
    client.connected = True
    with pytest.raises(RuntimeError, match="refused at"):
        await mcp_mod.FastMCPClient()._close(cast(mcp_mod.Client, client))
    await wait_for_background_ends()
    assert client.transport.closed is True


async def test_mcp_close_of_a_session_that_had_already_ended_is_no_failure(caplog):
    client = _RefusedClient(_FakeMCPTransport())
    with caplog.at_level(logging.INFO, logger=mcp_mod.__name__):
        await mcp_mod.FastMCPClient()._close(cast(mcp_mod.Client, client))
    await wait_for_background_ends()
    assert client.transport.closed is True
    [record] = [r for r in caplog.records if r.name == mcp_mod.__name__]
    assert record.levelno == logging.INFO
    assert "srv" in record.getMessage()
    assert "RuntimeError" in record.getMessage()
    # The refusal's own text can carry a URL's credential.
    assert "key=k" not in caplog.text


async def test_mcp_create_connect_timeout_raises_named(monkeypatch):
    # A connect/init that never completes is bounded by
    # MCP_CLIENT_CONNECT_TIMEOUT_SECONDS; the failure surfaces as ClientConnectError
    # (so the dispatch seam's unavailable-client handling catches it), the message
    # still names the env var, and the underlying TimeoutError is chained.
    class _BlockingClient(_FakeMCPClient):
        async def __aenter__(self):
            await asyncio.Event().wait()  # never set -> blocks forever
            return self

    _fake_mcp(monkeypatch, _BlockingClient, _FakeMCPTransport())
    monkeypatch.setenv("MCP_CLIENT_CONNECT_TIMEOUT_SECONDS", "0.01")
    reset_all_settings()
    try:
        with pytest.raises(ClientConnectError, match="MCP_CLIENT_CONNECT_TIMEOUT_SECONDS") as excinfo:
            async with client_ctx(
                mcp_mod.FastMCPClient, fresh=True, config={"title": "srv", "config": {"url": "http://h/mcp"}}
            ):
                pass
    finally:
        reset_all_settings()
    assert isinstance(excinfo.value.__cause__, TimeoutError)


async def test_every_caller_of_a_hung_mcp_server_fails_with_the_one_connect_they_wait_on(monkeypatch):
    connects = 0

    class _HungClient(_FakeMCPClient):
        async def __aenter__(self):
            nonlocal connects
            connects += 1
            await asyncio.Event().wait()
            return self

    async def call():
        async with client_ctx(mcp_mod.FastMCPClient, config={"title": "srv", "config": {"url": "http://h/mcp"}}):
            pass

    _fake_mcp(monkeypatch, _HungClient, _FakeMCPTransport())
    monkeypatch.setenv("MCP_CLIENT_CONNECT_TIMEOUT_SECONDS", "0.05")
    reset_all_settings()
    try:
        outcomes = await asyncio.gather(*(call() for _ in range(10)), return_exceptions=True)
    finally:
        reset_all_settings()
    assert [type(outcome) for outcome in outcomes] == [ClientConnectError] * 10
    assert connects == 1


async def test_mcp_create_connect_failure_raises_client_connect_error(monkeypatch):
    # A down upstream makes fastmcp's eager connect (__aenter__) raise a plain
    # RuntimeError; _create wraps ANY build failure in ClientConnectError chaining
    # the original, so the message text is preserved and the cause is the original.
    original = RuntimeError("Client failed to connect: connection refused")

    class _FailingClient(_FakeMCPClient):
        async def __aenter__(self):
            raise original

    _fake_mcp(monkeypatch, _FailingClient, _FakeMCPTransport())
    with pytest.raises(ClientConnectError, match="connection refused") as excinfo:
        await mcp_mod.FastMCPClient()._create(config={"title": "srv", "config": {"url": "http://h/mcp"}})
    assert excinfo.value.__cause__ is original
    # A ClientConnectError is a ClientDisconnectedError, so seam handling catches both.
    assert isinstance(excinfo.value, ClientDisconnectedError)


async def test_mcp_create_connect_failure_stands_when_closing_the_transport_fails_too(monkeypatch, caplog):
    original = RuntimeError("Client failed to connect: connection refused")
    close_failure = OSError("transport close boom")

    class _FailingClient(_FakeMCPClient):
        async def __aenter__(self):
            raise original

    _fake_mcp(monkeypatch, _FailingClient, _FakeMCPTransport(close_failure))
    with pytest.raises(ClientConnectError, match="connection refused") as excinfo:
        await mcp_mod.FastMCPClient()._create(config={"title": "srv", "config": {"url": "http://h/mcp"}})
    assert excinfo.value.__cause__ is original
    await wait_for_background_ends()
    [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "'srv'" in record.getMessage()
    assert record.exc_info is not None
    assert record.exc_info[1] is close_failure


async def test_mcp_create_closes_a_client_that_connected_while_its_failed_connect_was_ended(monkeypatch):
    connects = asyncio.Event()
    built = []

    class _LateClient(_FakeMCPClient):
        def __init__(self, transport, name):
            super().__init__(transport, name)
            self.entered = False
            built.append(self)

        async def __aenter__(self):
            await park_until(connects)
            self.entered = True
            return await super().__aenter__()

    class _LateTransport(_FakeMCPTransport):
        async def close(self):
            connects.set()
            await poll_until(lambda: built[0].entered)
            await super().close()

    _fake_mcp(monkeypatch, _LateClient, _LateTransport())
    connect = asyncio.create_task(
        mcp_mod.FastMCPClient()._create(config={"title": "srv", "config": {"url": "http://h/mcp"}})
    )
    await poll_until(lambda: bool(built))
    connect.cancel()
    with pytest.raises(asyncio.CancelledError):
        await connect
    await wait_for_background_ends()
    assert built[0].entered
    assert not built[0].is_connected()


async def test_mcp_create_invalid_url_raises_client_connect_error():
    # The transport is built inside the wrapped connect: a URL fastmcp cannot infer
    # a transport for surfaces as ClientConnectError, never a bare ValueError.
    with pytest.raises(ClientConnectError, match="Invalid URL") as excinfo:
        await mcp_mod.FastMCPClient()._create(config={"title": "srv", "config": {"url": "ftp://h/mcp"}})
    assert isinstance(excinfo.value.__cause__, ValueError)


async def test_mcp_create_cancelled_propagates_unwrapped(monkeypatch):
    # Cancellation is a BaseException, not caught by the Exception-wrapping in
    # _create; it must propagate as CancelledError, never as ClientConnectError.
    class _CancelledClient(_FakeMCPClient):
        async def __aenter__(self):
            raise asyncio.CancelledError

    _fake_mcp(monkeypatch, _CancelledClient, _FakeMCPTransport())
    with pytest.raises(asyncio.CancelledError):
        await mcp_mod.FastMCPClient()._create(config={"title": "srv", "config": {"url": "http://h/mcp"}})


def test_mcp_disconnection_exceptions():
    import anyio

    exc = mcp_mod.FastMCPClient()._disconnection_exceptions()
    assert anyio.ClosedResourceError in exc
    assert anyio.BrokenResourceError in exc
    # ConnectionError is inherited from the base isinstance set.
    assert ConnectionError in exc
    # RuntimeError is deliberately NOT in the blanket set: it is matched by
    # message via _is_disconnection_error, never wholesale.
    assert RuntimeError not in exc
    # httpx.TransportError is NOT in the blanket set: it is matched with the
    # timeout carve-out via _is_disconnection_error, never wholesale (that would
    # also evict on a slow-not-dead TimeoutException).
    assert httpx.TransportError not in exc


def test_mcp_runtime_error_matched_by_message_only():
    import anyio

    client = mcp_mod.FastMCPClient()
    # Loop-bound RuntimeErrors from anyio/asyncio count as disconnections.
    assert client._is_disconnection_error(RuntimeError("Event loop is closed")) is True
    assert client._is_disconnection_error(RuntimeError("got Future attached to a different loop")) is True
    # An arbitrary RuntimeError from caller code does not tear down the pool.
    assert client._is_disconnection_error(RuntimeError("caller bug")) is False
    # The declared set still matches via the base predicate.
    assert client._is_disconnection_error(anyio.ClosedResourceError()) is True


def test_mcp_httpx_transport_error_evicts_except_timeout():
    client = mcp_mod.FastMCPClient()
    # A transport-level failure (connect/read error) means the connection is
    # dead — evict.
    assert client._is_disconnection_error(httpx.ConnectError("connection refused")) is True
    assert client._is_disconnection_error(httpx.ReadError("read failed")) is True
    # A timeout means slow, not dead: it must NOT evict (avoids reconnect churn).
    assert client._is_disconnection_error(httpx.ConnectTimeout("too slow")) is False
    assert client._is_disconnection_error(httpx.ReadTimeout("too slow")) is False
    # A non-transport httpx error (e.g. an HTTP status) is not a disconnection.
    assert client._is_disconnection_error(httpx.HTTPError("boom")) is False


def test_mcp_mcperror_evicts_only_on_connection_closed_code():
    from mcp.shared.exceptions import McpError
    from mcp.types import CONNECTION_CLOSED, INTERNAL_ERROR, ErrorData

    client = mcp_mod.FastMCPClient()
    # The connection-closed protocol code marks a dead session — evict.
    closed = McpError(ErrorData(code=CONNECTION_CLOSED, message="connection closed"))
    assert client._is_disconnection_error(closed) is True
    # Any other MCP error code (tool error, internal error) is caller-visible and
    # must not tear down the pool.
    other = McpError(ErrorData(code=INTERNAL_ERROR, message="tool blew up"))
    assert client._is_disconnection_error(other) is False


def test_mcp_mcperror_evicts_on_session_terminated_shape():
    from mcp.shared.exceptions import McpError
    from mcp.types import ErrorData

    client = mcp_mod.FastMCPClient()
    # The streamable-http SDK's stale-session rejection after an upstream restart
    # (HTTP 404 -> this exact code+message) marks a dead session — evict.
    terminated = McpError(
        ErrorData(code=lost_mod._SESSION_TERMINATED_CODE, message=lost_mod._SESSION_TERMINATED_MESSAGE)
    )
    assert client._is_disconnection_error(terminated) is True
    # The same code carrying a different message is not the session-terminated
    # shape — caller-visible, must not evict.
    nearby_code = McpError(ErrorData(code=lost_mod._SESSION_TERMINATED_CODE, message="something else"))
    assert client._is_disconnection_error(nearby_code) is False
    # The session-terminated message on a different code is likewise not a match.
    other_code = McpError(ErrorData(code=-32600, message=lost_mod._SESSION_TERMINATED_MESSAGE))
    assert client._is_disconnection_error(other_code) is False


def test_mcp_dead_session_messages_evict():
    client = mcp_mod.FastMCPClient()
    # Each fastmcp dead-session RuntimeError message evicts the pooled corpse.
    for message in lost_mod.DEAD_SESSION_ERROR_MARKERS:
        assert client._is_disconnection_error(RuntimeError(message)) is True
    # The full fastmcp "not connected" message (superstring of the marker) matches.
    assert (
        client._is_disconnection_error(
            RuntimeError("Client is not connected. Use the 'async with client:' context manager first.")
        )
        is True
    )
    # A RuntimeError from caller code carrying none of the markers does not evict.
    assert client._is_disconnection_error(RuntimeError("something else entirely")) is False


# ---------------------------------------------------------------------------
# curl client (extra `curl`)
# ---------------------------------------------------------------------------
async def test_curl_create_builds_the_session_from_session_params_only(monkeypatch):
    captured = {}

    class _FakeSession:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.acurl = kwargs["async_curl"]
            self.closed = False

        async def close(self):
            self.closed = True

    monkeypatch.setattr(curl_mod.requests, "AsyncSession", _FakeSession)
    caller_params = {"session_params": {"timeout": 10}, "share_key": "shared-a"}
    session = await curl_mod.CurlClient()._create(**caller_params)
    # share_key selects the pool and never reaches the session; the caller's dict is never mutated.
    # The session drives its transfers through the client's own empty-context AsyncCurl.
    assert isinstance(captured.pop("async_curl"), curl_mod._EmptyContextAsyncCurl)
    assert captured == {"timeout": 10}
    assert caller_params == {"session_params": {"timeout": 10}, "share_key": "shared-a"}
    await curl_mod.CurlClient()._close(session)
    assert cast(_FakeSession, session).closed is True
    assert session.acurl._curlm is None  # the client closed the AsyncCurl it supplied


async def test_curl_create_refuses_a_caller_supplied_async_curl():
    with pytest.raises(TypeError, match="async_curl"):
        await curl_mod.CurlClient()._create(session_params={"async_curl": object()})


def test_curl_share_key_is_part_of_the_pool_identity():
    client = curl_mod.CurlClient()
    params = {"timeout": 10}
    assert client.pool_key(session_params=params, share_key="a") == client.pool_key(
        session_params=dict(params), share_key="a"
    )
    assert client.pool_key(session_params=params, share_key="a") != client.pool_key(
        session_params=params, share_key="b"
    )
    assert client.pool_key(session_params=params, share_key="a") != client.pool_key(session_params=params)


async def test_curl_callers_with_different_share_keys_lease_different_sessions(monkeypatch):

    class _FakeSession:
        def __init__(self, **kwargs):
            self.acurl = kwargs["async_curl"]
            self.closed = False

        async def close(self):
            self.closed = True

    monkeypatch.setattr(curl_mod.requests, "AsyncSession", _FakeSession)
    client = curl_mod.CurlClient()
    async with client.current(session_params={}, share_key="a") as first:
        async with client.current(session_params={}, share_key="a") as again:
            assert again is first
        async with client.current(session_params={}, share_key="b") as other:
            assert other is not first
    await client.close(session_params={}, share_key="a")
    await client.close(session_params={}, share_key="b")


async def test_curl_session_params_reach_the_session_verbatim_so_an_unknown_one_fails_loudly():
    with pytest.raises(TypeError):
        await curl_mod.CurlClient()._create(session_params={"not_a_session_option": "x"})


async def test_curl_create_rejects_unknown_kwarg():
    # An unknown connection kwarg is a typo that would split the pool key into a
    # separate mis-configured session — reject it loudly instead.
    with pytest.raises(ValueError, match="unknown connection kwarg"):
        await curl_mod.CurlClient()._create(session_params={"timeout": 10}, bogus=1)


async def test_curl_close_noop_on_falsy():
    # A falsy client short-circuits (no .close call) without error.
    await curl_mod.CurlClient()._close(cast(curl_mod.requests.AsyncSession, None))


def test_curl_disconnection_exceptions():
    import anyio
    from curl_cffi.requests.exceptions import SessionClosed

    exc = curl_mod.CurlClient()._disconnection_exceptions()
    assert anyio.ClosedResourceError in exc
    assert SessionClosed in exc
    # RuntimeError is deliberately NOT in the blanket set: it is matched by
    # message via _is_disconnection_error, never wholesale.
    assert RuntimeError not in exc


def test_curl_runtime_error_matched_by_message_only():
    from curl_cffi.requests.exceptions import SessionClosed

    client = curl_mod.CurlClient()
    # Loop-bound RuntimeErrors from curl_cffi/anyio count as disconnections.
    assert client._is_disconnection_error(RuntimeError("Event loop is closed")) is True
    assert client._is_disconnection_error(RuntimeError("got Future attached to a different loop")) is True
    # An arbitrary RuntimeError from caller code does not tear down the pool.
    assert client._is_disconnection_error(RuntimeError("caller bug")) is False
    # The declared set still matches via the base predicate.
    assert client._is_disconnection_error(SessionClosed("closed")) is True


# ---------------------------------------------------------------------------
# Postgres client (extra `postgres`)
# ---------------------------------------------------------------------------
async def test_pg_create_requires_dsn():
    with pytest.raises(KeyError, match="dsn"):
        await pg_mod.PostgresClient()._create()


async def test_pg_create_rejects_empty_or_nonstring_dsn():
    with pytest.raises(ValueError, match="non-empty string"):
        await pg_mod.PostgresClient()._create(dsn="")
    with pytest.raises(ValueError, match="non-empty string"):
        await pg_mod.PostgresClient()._create(dsn=123)


async def test_pg_create_rejects_unknown_kwarg():
    with pytest.raises(ValueError, match="unknown connection kwarg"):
        await pg_mod.PostgresClient()._create(dsn="postgresql://u@h/db", bogus=1)


async def test_pg_create_proves_connection_then_opens_pool_and_close(monkeypatch):
    captured = {}
    order = []

    probe = FakeProbe()

    async def _fake_connect(conninfo):
        order.append(("probe", conninfo))
        return probe

    class _FakePool:
        @staticmethod
        async def check_connection(conn):
            pass

        def __init__(self, **kwargs):
            order.append(("pool", None))
            captured.update(kwargs)
            self.opened = False
            self.closed = False

        async def open(self, *, wait=False, timeout=None):
            self.opened = True
            self.open_wait = wait
            self.open_timeout = timeout

        async def close(self):
            self.closed = True

    monkeypatch.setattr(pg_mod.AsyncConnection, "connect", _fake_connect)
    monkeypatch.setattr(pg_mod, "_CancelSurfacingPool", _FakePool)
    pool = await pg_mod.PostgresClient()._create(dsn="postgresql://u@h/db", min_size=3, max_size=7)
    fake = cast(_FakePool, pool)
    # The first connection is proven — with the SAME DSN, closed at once — BEFORE the pool is built.
    assert order == [("probe", "postgresql://u@h/db"), ("pool", None)]
    assert probe.closed is True
    assert captured["conninfo"] == "postgresql://u@h/db"
    assert captured["min_size"] == 3
    assert captured["max_size"] == 7
    assert captured["open"] is False  # opened explicitly after construction
    assert captured["check"] is _FakePool.check_connection  # liveness check on checkout
    assert fake.opened is True
    # The initial fill is awaited here (wait=True) so a one-shot command can exit,
    # bounded by the DSN-derived budget (this DSN sets no connect_timeout → 30.0).
    assert fake.open_wait is True
    assert fake.open_timeout == pg_mod._open_timeout("postgresql://u@h/db", 3)
    await pg_mod.PostgresClient()._close(pool)
    assert fake.closed is True


def test_pg_disconnection_exceptions():
    import psycopg

    assert pg_mod.PostgresClient()._disconnection_exceptions() == (psycopg.OperationalError,)


def _pg_fake_pool(monkeypatch):
    """Make ``PostgresClient`` pool a fake whose ``closed`` flag records its close; the pools it makes, in order."""
    made = []

    class _FakePool:
        closed = False

    async def _create(self, **kwargs):
        made.append(_FakePool())
        return made[-1]

    async def _close(self, client):
        client.closed = True

    monkeypatch.setattr(pg_mod.PostgresClient, "_create", _create)
    monkeypatch.setattr(pg_mod.PostgresClient, "_close", _close)
    return made


def test_pg_pool_timeout_is_an_unavailable_transport_error():
    from psycopg_pool import PoolTimeout

    timeout = PoolTimeout("couldn't get a connection after 30.00 sec")
    assert error_kind(timeout) is ErrorKind.UNAVAILABLE
    assert is_transport_error(timeout) is True


def _pg_server_error(severity: bytes) -> Exception:
    """An operational error as the server sends it, under a connection-class code whatever its ``severity``."""
    from psycopg.errors import SqlclientUnableToEstablishSqlconnection
    from psycopg.pq import DiagnosticField

    return SqlclientUnableToEstablishSqlconnection(
        "refused", info={DiagnosticField.SEVERITY_NONLOCALIZED: severity, DiagnosticField.SQLSTATE: b"08001"}
    )


@pytest.mark.parametrize(
    "make_error",
    [lambda: _pg_server_error(b"ERROR"), lambda: _pg_lost_connection_error()],
    ids=["server_error", "lost_connection"],
)
def test_pg_operational_error_is_an_unavailable_transport_error(make_error):
    error = make_error()
    assert error_kind(error) is ErrorKind.UNAVAILABLE
    assert is_transport_error(error) is True


def _pg_lost_connection_error() -> Exception:
    import psycopg

    return psycopg.OperationalError("server closed the connection unexpectedly")


def _pg_pool_timeout_error() -> Exception:
    from psycopg_pool import PoolTimeout

    return PoolTimeout("couldn't get a connection after 30.00 sec")


@pytest.mark.parametrize(
    "make_error",
    [
        _pg_lost_connection_error,
        lambda: _pg_server_error(b"FATAL"),
        lambda: _pg_server_error(b"PANIC"),
    ],
    ids=["operational_error", "server_fatal", "server_panic"],
)
async def test_pg_operational_error_in_a_lease_evicts_the_pool(monkeypatch, make_error):

    from tai42_kit.loop_bound import release_loop_bound_resources

    made = _pg_fake_pool(monkeypatch)
    client = pg_mod.PostgresClient()
    try:
        with pytest.raises(ClientDisconnectedError):
            async with client.current(dsn="postgresql://u@h/db"):
                raise make_error()
        assert made[0].closed is True
        async with client.current(dsn="postgresql://u@h/db") as fresh:
            assert fresh is not made[0]
    finally:
        await release_loop_bound_resources()


@pytest.mark.parametrize(
    "make_error", [lambda: _pg_server_error(b"ERROR"), _pg_pool_timeout_error], ids=["server_error", "pool_timeout"]
)
async def test_pg_error_that_loses_no_connection_goes_through_and_keeps_the_pool(monkeypatch, make_error):
    from tai42_kit.loop_bound import release_loop_bound_resources

    made = _pg_fake_pool(monkeypatch)
    client = pg_mod.PostgresClient()
    error = make_error()
    try:
        with pytest.raises(type(error)) as raised:
            async with client.current(dsn="postgresql://u@h/db"):
                raise error
        assert raised.value is error
        assert made[0].closed is False
        async with client.current(dsn="postgresql://u@h/db") as again:
            assert again is made[0]
    finally:
        await release_loop_bound_resources()


def test_pg_pool_key_from_settings():
    s = PostgresConnectionSettings(pg_host="h", pg_port=5433, pg_db="d", pg_user="u", pg_password=SecretStr("p"))
    kw = s.client_kwargs()
    assert kw == {
        "dsn": "postgresql://u:p@h:5433/d?connect_timeout=10&options=-c%20statement_timeout%3D60000",
        "min_size": 2,
        "max_size": 10,
        "retry_attempts": 0,
        "env_prefix": "",
    }
