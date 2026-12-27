"""Which redis-py errors are failures of the Redis transport, and which are the server's own answer."""

from __future__ import annotations

import asyncio
import socket

import pytest
from redis.exceptions import AuthenticationError, BusyLoadingError, RedisError, ResponseError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from tai42_contract.errors import ErrorKind, error_kind, is_transport_error

from tai42_kit.clients.impl.redis import async_redis_from_url
from tai42_kit.llm.checkpoint.redis_saver import GuardedAsyncRedisSaver

from ._redis_stub import serving_stub


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (RedisConnectionError("Connection closed by server."), ErrorKind.UNAVAILABLE),
        (BusyLoadingError("Redis is loading the dataset in memory"), ErrorKind.UNAVAILABLE),
        (RedisTimeoutError("Timeout reading from the socket"), ErrorKind.TIMED_OUT),
    ],
)
def test_a_connection_not_had_or_not_kept_is_a_transport_error(error: RedisError, kind: ErrorKind) -> None:
    assert error_kind(error) is kind
    assert is_transport_error(error) is True


def test_an_error_the_server_answers_is_no_transport_error() -> None:
    assert is_transport_error(ResponseError("wrong type")) is False


async def test_a_refused_password_is_no_transport_error() -> None:
    async with serving_stub(password="right") as stub:
        client = async_redis_from_url(f"redis://:wrong@127.0.0.1:{stub.port}/0")
        try:
            with pytest.raises(AuthenticationError) as raised:
                await client.ping()
        finally:
            await client.aclose()
    assert is_transport_error(raised.value) is False


async def _read_a_checkpoint(port: int, *, socket_timeout: float | None = None) -> BaseException:
    client = async_redis_from_url(f"redis://127.0.0.1:{port}/0", socket_timeout=socket_timeout)
    saver = GuardedAsyncRedisSaver(redis_client=client, search_client=client)
    try:
        with pytest.raises(RedisError) as raised:
            await saver.aget_tuple({"configurable": {"thread_id": "t1", "checkpoint_ns": ""}})
    finally:
        await client.aclose()
    return raised.value


async def test_a_checkpoint_read_on_a_dead_port_is_an_unavailable_transport_error() -> None:
    with socket.socket() as freed:
        freed.bind(("127.0.0.1", 0))
        port = freed.getsockname()[1]
    error = await _read_a_checkpoint(port)
    assert error_kind(error) is ErrorKind.UNAVAILABLE
    assert is_transport_error(error) is True


async def test_a_checkpoint_read_a_silent_server_never_answers_is_a_timed_out_transport_error() -> None:
    async def _silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()
        writer.close()

    async with await asyncio.start_server(_silent, "127.0.0.1", 0) as server:
        error = await _read_a_checkpoint(server.sockets[0].getsockname()[1], socket_timeout=0.2)
    assert error_kind(error) is ErrorKind.TIMED_OUT
    assert is_transport_error(error) is True
