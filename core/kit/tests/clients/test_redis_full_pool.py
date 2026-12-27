"""A caller the full pool of a shared Redis client refuses fails alone; a lost connection still closes the client."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, cast

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import MaxConnectionsError
from tai42_contract.errors import ClientDisconnectedError, ErrorKind, error_kind, is_transport_error

from tai42_kit.clients import PooledClient, client_ctx
from tai42_kit.clients.impl.redis import RedisClient, SyncRedisClient
from tai42_kit.clients.impl.redis_connections import EmptyContextConnectionPool
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, wait_reached

_CLIENTS = [pytest.param(RedisClient, id="async"), pytest.param(SyncRedisClient, id="sync")]


@dataclass
class _Server:
    """A stub server that answers ``GET held`` once released, or closes its connection; anything else at once."""

    url: str = ""
    held: asyncio.Event = field(default_factory=asyncio.Event)
    released: asyncio.Event = field(default_factory=asyncio.Event)
    drops: bool = False

    async def answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while header := await reader.readline():
                words = []
                for _ in range(int(header[1:])):
                    length = int((await reader.readline())[1:])
                    words.append((await reader.readexactly(length + 2))[:-2])
                if words == [b"GET", b"held"]:
                    self.held.set()
                    await park_until(self.released)
                    if self.drops:
                        return
                writer.write(b"+OK\r\n")
                await writer.drain()
        finally:
            writer.close()


@asynccontextmanager
async def _serving() -> AsyncIterator[_Server]:
    stub = _Server()
    async with await asyncio.start_server(stub.answer, "127.0.0.1", 0) as server:
        stub.url = f"redis://127.0.0.1:{server.sockets[0].getsockname()[1]}/0"
        try:
            yield stub
        finally:
            stub.released.set()


async def _get(redis: Any, key: str) -> Any:
    if isinstance(redis.connection_pool, EmptyContextConnectionPool):
        return await redis.get(key)
    return await asyncio.to_thread(redis.get, key)


async def _leased_get(client: type[PooledClient[Any]], key: str, options: dict[str, Any]) -> tuple[Any, Any]:
    """The shared client a lease hands out and its answer for ``key``, a full pool refusing without a wait."""
    async with client_ctx(client, **options) as redis:
        if isinstance(redis.connection_pool, EmptyContextConnectionPool):
            cast("Any", redis.connection_pool).timeout = 0
        return redis, await _get(redis, key)


async def _in_time[T](awaited: Awaitable[T]) -> T:
    return await asyncio.wait_for(awaited, WAIT_TIMEOUT_S)


@pytest.mark.parametrize("client", _CLIENTS)
async def test_a_caller_a_full_pool_refuses_fails_alone_and_the_shared_client_goes_on(
    client: type[PooledClient[Any]],
) -> None:
    async with _serving() as server:
        options = {"url": server.url, "max_connections": 1}
        under_way = asyncio.create_task(_leased_get(client, "held", options))
        await wait_reached(server.held, "the held read")

        with pytest.raises(RedisConnectionError) as refused:
            await _in_time(_leased_get(client, "other", options))

        assert isinstance(refused.value, MaxConnectionsError)
        assert (error_kind(refused.value), is_transport_error(refused.value)) == (ErrorKind.UNAVAILABLE, True)
        server.released.set()
        shared, answered = await _in_time(under_way)
        again, answered_again = await _in_time(_leased_get(client, "other", options))
        assert (answered, answered_again) == (b"OK", b"OK")
        assert again is shared
        await client().close(**options)


@pytest.mark.parametrize("client", _CLIENTS)
async def test_a_lost_connection_closes_the_shared_client_and_the_next_caller_gets_a_new_one(
    client: type[PooledClient[Any]],
) -> None:
    async with _serving() as server:
        options = {"url": server.url, "max_connections": 1}
        first, _ = await _in_time(_leased_get(client, "other", options))
        server.drops = True
        server.released.set()

        with pytest.raises(ClientDisconnectedError):
            await _in_time(_leased_get(client, "held", options))

        second, answered = await _in_time(_leased_get(client, "other", options))
        assert answered == b"OK"
        assert second is not first
        await client().close(**options)


@pytest.mark.parametrize("client", _CLIENTS)
async def test_a_connection_that_cannot_be_built_is_no_full_pool(client: type[PooledClient[Any]]) -> None:
    options = {"url": "redis://127.0.0.1:1/0?protocol=9", "max_connections": 1}
    with pytest.raises(ClientDisconnectedError, match="protocol must be either 2 or 3"):
        await _in_time(_leased_get(client, "other", options))


@pytest.mark.parametrize("client", _CLIENTS)
async def test_a_server_that_takes_no_connection_is_a_lost_connection(client: type[PooledClient[Any]]) -> None:
    async with _serving() as server:
        options = {"url": server.url, "max_connections": 1}
    with pytest.raises(ClientDisconnectedError):
        await _in_time(_leased_get(client, "other", options))
