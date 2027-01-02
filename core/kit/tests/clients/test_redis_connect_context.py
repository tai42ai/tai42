"""The kit's Redis clients connect from an empty context, never their caller's.

A transport keeps the context it was opened in for the connection's life, and a pooled
connection outlives the caller whose command opened it. Each case opens a connection from
a caller whose context holds a marker object and checks the marker is collected once the
caller is gone while the connection stays pooled. A sync socket keeps no context, so the
sync cases read what the socket open sees of its caller. The server is an in-process stub
that answers every command the client sends while it connects and pings.
"""

from __future__ import annotations

import asyncio
import contextvars
import gc
import logging
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import pytest
from redis import exceptions as redis_exceptions
from redis.asyncio import Redis as AsyncRedis
from redis.asyncio.connection import (
    AbstractConnection,
    Connection,
    ConnectionPool,
    SSLConnection,
    UnixDomainSocketConnection,
)
from redis.connection import Connection as SyncConnection
from redis.connection import SSLConnection as SyncSSLConnection
from redis.connection import UnixDomainSocketConnection as SyncUnixDomainSocketConnection

from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl import redis as redis_impl
from tai42_kit.clients.impl.redis import KitSyncRedis, RedisClient, async_redis_from_url, redis_from_url_kwargs
from tai42_kit.clients.impl.redis_connections import EmptyContextConnectionPool, kit_sync_connection_class
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until

from ._redis_pool_kwargs import comparable_connection_kwargs

_caller: contextvars.ContextVar[object] = contextvars.ContextVar("caller")


class _Marker:
    """An object only the caller's context holds."""


@dataclass
class _Stub:
    """A running stub server: the URL a client dials, how many connections it accepted, and whether one closed."""

    url: str = ""
    connections: int = 0
    closed: asyncio.Event = field(default_factory=asyncio.Event)


def _command_answerer(stub: _Stub, *, close_after_ping: bool = False):
    """A connection handler answering each RESP command: ``+PONG`` to a PING, ``+OK`` to anything else.

    A ``HELLO 3`` is answered with the RESP3 map that names protocol 3.

    With ``close_after_ping`` it closes the first connection once it has answered a PING.
    """

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        stub.connections += 1
        first = stub.connections == 1
        try:
            while header := await reader.readline():
                words = []
                for _ in range(int(header[1:])):
                    length = int((await reader.readline())[1:])
                    words.append((await reader.readexactly(length + 2))[:-2].upper())
                if words[0] == b"HELLO" and words[1:2] == [b"3"]:
                    writer.write(b"%1\r\n$5\r\nproto\r\n:3\r\n")
                else:
                    writer.write(b"+PONG\r\n" if words[0] == b"PING" else b"+OK\r\n")
                await writer.drain()
                if close_after_ping and first and words[0] == b"PING":
                    return
        finally:
            writer.close()
            if first:
                stub.closed.set()

    return answer


@asynccontextmanager
async def _tcp_stub(*, close_after_ping: bool = False) -> AsyncIterator[_Stub]:
    stub = _Stub()
    server = await asyncio.start_server(_command_answerer(stub, close_after_ping=close_after_ping), "127.0.0.1", 0)
    async with server:
        stub.url = f"redis://127.0.0.1:{server.sockets[0].getsockname()[1]}/0"
        yield stub


@asynccontextmanager
async def _unix_stub(uds_dir: Path) -> AsyncIterator[_Stub]:
    stub = _Stub()
    path = uds_dir / "redis.sock"
    server = await asyncio.start_unix_server(_command_answerer(stub), path=str(path))
    async with server:
        stub.url = f"unix:{path}"
        yield stub


async def _caller_marker_after(command: Callable[[], Awaitable[object]]) -> weakref.ref[_Marker]:
    """Run ``command`` in a caller task whose context holds a marker; return a weak reference to the marker."""

    async def caller() -> weakref.ref[_Marker]:
        marker = _Marker()
        _caller.set(marker)
        await command()
        return weakref.ref(marker)

    marker = await asyncio.create_task(caller())
    # The finished caller task is dropped once the loop has run the callbacks it scheduled.
    await asyncio.sleep(0)
    gc.collect()
    return marker


async def test_a_pooled_client_connection_keeps_no_context_of_the_caller_that_opened_it() -> None:
    async with _tcp_stub() as stub:
        url = stub.url
        client = RedisClient()

        async def ping() -> None:
            async with client_ctx(RedisClient, url=url) as redis:
                assert await redis.ping() is True

        try:
            marker = await _caller_marker_after(ping)
            async with client.current(url=url) as redis:
                assert len(redis.connection_pool._available_connections) == 1
            assert marker() is None
        finally:
            await client.close(url=url)


async def test_a_unix_socket_connection_keeps_no_context_of_its_caller(uds_dir: Path) -> None:
    async with _unix_stub(uds_dir) as stub:
        redis = async_redis_from_url(stub.url)
        try:
            marker = await _caller_marker_after(redis.ping)
            assert marker() is None
        finally:
            await redis.aclose()


async def test_a_reconnect_of_a_pooled_connection_keeps_no_context_of_its_caller() -> None:
    async with _tcp_stub() as stub:
        redis = async_redis_from_url(stub.url)
        try:
            await redis.ping()
            # The pooled connection is closed and kept in the pool; the next checkout reconnects it.
            await cast("ConnectionPool", redis.connection_pool).disconnect()
            marker = await _caller_marker_after(redis.ping)
            assert stub.connections == 2
            assert marker() is None
        finally:
            await redis.aclose()


async def test_more_callers_than_the_cap_are_each_served_once_a_connection_is_returned() -> None:
    async with _tcp_stub() as stub:
        redis = async_redis_from_url(stub.url, max_connections=2)
        try:
            assert await asyncio.gather(*(redis.ping() for _ in range(9))) == [True] * 9
        finally:
            await redis.aclose()
        assert stub.connections == 2


async def test_a_wait_for_a_connection_that_runs_out_is_a_connection_error() -> None:
    async with _tcp_stub() as stub:
        redis = async_redis_from_url(stub.url, max_connections=1)
        pool = cast("EmptyContextConnectionPool", redis.connection_pool)
        assert pool.timeout == 20
        pool.timeout = 0
        held = await pool.get_connection()
        try:
            with pytest.raises(redis_exceptions.MaxConnectionsError, match=r"^No connection available\.$"):
                await redis.ping()
        finally:
            await pool.release(held)
        assert await redis.ping() is True
        await redis.aclose()


def test_a_pool_given_no_cap_has_none() -> None:
    capped = ConnectionPool()
    assert EmptyContextConnectionPool().max_connections == capped.max_connections
    assert EmptyContextConnectionPool(max_connections=None).max_connections == capped.max_connections


@pytest.mark.parametrize(
    ("url", "url_class"),
    [
        ("redis://127.0.0.1:6379/0", Connection),
        ("rediss://127.0.0.1:6380/0", SSLConnection),
        ("unix:///run/redis.sock", UnixDomainSocketConnection),
    ],
    ids=["tcp", "tls", "unix"],
)
def test_every_url_scheme_selects_its_connection_with_an_empty_context_connect(
    url: str, url_class: type[AbstractConnection]
) -> None:
    connection_class = async_redis_from_url(url).connection_pool.connection_class
    assert issubclass(connection_class, url_class)
    assert connection_class._connect is not url_class._connect


def test_the_client_is_the_from_url_client_over_the_empty_context_pool() -> None:
    url = "redis://127.0.0.1:6379/3?socket_timeout=2"
    built = async_redis_from_url(url, decode_responses=True, max_connections=7)
    plain = AsyncRedis.from_url(url, decode_responses=True, max_connections=7)
    assert comparable_connection_kwargs(built.connection_pool.connection_kwargs) == comparable_connection_kwargs(
        plain.connection_pool.connection_kwargs
    )
    assert built.connection_pool.max_connections == plain.connection_pool.max_connections
    assert built.auto_close_connection_pool is plain.auto_close_connection_pool is True


def test_a_connection_class_without_an_empty_context_connect_is_refused() -> None:
    class _OtherConnection(Connection):
        pass

    with pytest.raises(TypeError, match="no empty-context connect is defined for the Redis connection class"):
        EmptyContextConnectionPool(connection_class=_OtherConnection)


async def test_a_direct_socket_open_keeps_no_context_of_its_caller() -> None:
    # The socket open every connect path reaches on every redis-py major, called the way a
    # command's reconnect and the sentinel connect call it.
    async with _tcp_stub() as stub:
        connection = cast("AbstractConnection", async_redis_from_url(stub.url).connection_pool.make_connection())
        try:
            marker = await _caller_marker_after(connection._connect)
            assert connection.is_connected
            assert marker() is None
        finally:
            await connection.disconnect()


async def test_a_commands_reconnect_under_the_retry_keeps_no_context_of_its_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _tcp_stub(close_after_ping=True) as stub:
        redis = async_redis_from_url(**redis_from_url_kwargs({"url": stub.url, "retry_attempts": 1}))
        try:
            await redis.ping()
            await asyncio.wait_for(stub.closed.wait(), WAIT_TIMEOUT_S)
            # The client's idle connection has read the stub's close.
            [idle] = redis.connection_pool._available_connections
            await poll_until(lambda: idle._reader is not None and idle._reader.at_eof())
            # The retry's WARNING record holds the failed read's error, whose traceback holds
            # the caller's frames; a record kept by the test's log capture would keep the
            # caller's context alive, so the kit logger's records stay with it here.
            monkeypatch.setattr(logging.getLogger(redis_impl.__name__), "propagate", False)
            marker = await _caller_marker_after(redis.ping)
            assert stub.connections == 2
            assert marker() is None
        finally:
            await redis.aclose()


async def test_a_caller_cancelled_while_connecting_leaves_no_kit_task_running() -> None:
    accepted = asyncio.Event()
    handlers: set[asyncio.Task[object]] = set()

    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # Accepts the socket and never answers the handshake.
        handler = asyncio.current_task()
        assert handler is not None
        handlers.add(handler)
        accepted.set()
        await reader.read()
        writer.close()

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    async with server:
        redis = async_redis_from_url(f"redis://127.0.0.1:{server.sockets[0].getsockname()[1]}/0")
        try:

            async def ping() -> None:
                await redis.ping()

            before = asyncio.all_tasks()
            caller = asyncio.create_task(ping())
            await asyncio.wait_for(accepted.wait(), WAIT_TIMEOUT_S)
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
            await asyncio.sleep(0)
            started = asyncio.all_tasks() - before - handlers - {caller}
            assert started == set()
        finally:
            await redis.aclose()


async def test_a_caller_cancelled_as_its_socket_opens_leaves_no_open_connection_pooled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The cancel lands after the socket opened and before the handshake ran.
    async with _tcp_stub() as stub:
        redis = async_redis_from_url(stub.url)
        caller: asyncio.Task[object] | None = None
        open_socket = Connection._connect

        async def open_then_cancel_caller(self: Connection) -> None:
            await open_socket(self)
            monkeypatch.setattr(Connection, "_connect", open_socket)
            assert caller is not None
            caller.cancel()

        async def ping() -> None:
            await redis.ping()

        monkeypatch.setattr(Connection, "_connect", open_then_cancel_caller)
        try:
            caller = asyncio.create_task(ping())
            with pytest.raises(asyncio.CancelledError):
                await caller
            pooled = redis.connection_pool._available_connections
            assert len(pooled) == 1
            assert not pooled[0].is_connected
            assert await redis.ping() is True
        finally:
            await redis.aclose()


@pytest.mark.parametrize("own_class", [False, True], ids=["redis-py's class", "a pool owner's class"])
async def test_a_sync_connections_connect_and_reconnect_see_nothing_of_their_caller(
    monkeypatch: pytest.MonkeyPatch, own_class: bool
) -> None:
    seen: list[object] = []
    open_socket = SyncConnection._connect

    def recording(self: SyncConnection) -> object:
        seen.append(_caller.get(None))
        return open_socket(self)

    monkeypatch.setattr(SyncConnection, "_connect", recording)

    class _OwnConnection(SyncConnection):
        pass

    async with _tcp_stub() as stub:
        redis = KitSyncRedis.from_url(stub.url, connection_class=_OwnConnection if own_class else SyncConnection)

        def ping_twice() -> None:
            assert redis.ping() is True
            redis.connection_pool.disconnect()
            assert redis.ping() is True

        reset = _caller.set(_Marker())
        try:
            await asyncio.to_thread(ping_twice)
        finally:
            _caller.reset(reset)
            await asyncio.to_thread(redis.close)
    assert seen == [None, None]


@pytest.mark.parametrize("base", [SyncConnection, SyncSSLConnection, SyncUnixDomainSocketConnection])
def test_every_sync_connection_class_has_an_empty_context_connect(base: type[SyncConnection]) -> None:
    assert kit_sync_connection_class(base)._connect is not base._connect
