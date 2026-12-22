"""The release of an engine response: a connection the release closes is closed once the block ends."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import socket
import ssl
import struct
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import aiohttp  # pyright: ignore[reportMissingImports]
import anyio
import pytest
from aiodocker import Docker  # pyright: ignore[reportMissingImports]

from tai42_sandbox_docker.engine_connection import engine_response

from ..attach.engine_peer import (  # noqa: TID252 shared with the exec-attachment tests
    EnginePeer,
    PeerConnection,
    engine_certs,
    read_request,
)

# How long a busy engine waits after the client's close_notify before it ends the connection (with its
# own close_notify or a reset): the close ends after the block would have ended without waiting for it.
_ENGINE_LATE_END_SECONDS = 0.5

# How long the client waits for the engine to answer its close_notify before it drops the connection.
_SSL_SHUTDOWN_TIMEOUT_SECONDS = 0.5

# How long one side of a test waits for the other's step before the test fails instead of hanging.
_STEP_TIMEOUT_SECONDS = 20

_ABORTIVE_END_MESSAGE = "a connection to the Docker engine its response's release closed ended abortively: "

_STREAM_HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n"
_EVENT_CHUNK = b"3\r\n{}\n\r\n"
_WHOLE_ANSWER = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"


def _stream_then_close_late(conn: PeerConnection) -> None:
    """A busy engine: it starts an event stream, then answers the client's close_notify late."""
    conn.sock.sendall(_STREAM_HEAD + _EVENT_CHUNK)
    conn.wait_for_client_end()
    time.sleep(_ENGINE_LATE_END_SECONDS)
    conn.end_output()


def _stream_then_reset(conn: PeerConnection, *, before_reset: Callable[[], None] = lambda: None) -> None:
    """An engine that starts an event stream; after the close_notify and ``before_reset`` it resets the connection."""
    conn.sock.sendall(_STREAM_HEAD + _EVENT_CHUNK)
    conn.wait_for_client_end()
    before_reset()
    conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    conn.sock.close()


# A busy engine: the close the release asked for ends after the block would have ended without waiting for it.
_stream_then_reset_late = functools.partial(
    _stream_then_reset, before_reset=functools.partial(time.sleep, _ENGINE_LATE_END_SECONDS)
)


def _stream_then_never_close(conn: PeerConnection) -> None:
    """A stalled engine: it starts an event stream, then never answers the client's close_notify."""
    conn.sock.sendall(_STREAM_HEAD + _EVENT_CHUNK)
    conn.wait_for_client_end()
    conn.wait_for_client_drop()


def _answer_two_requests(conn: PeerConnection) -> None:
    """An engine that answers the first request whole, then a second one on the same connection."""
    conn.sock.sendall(_WHOLE_ANSWER)
    read_request(conn.sock)
    conn.sock.sendall(_WHOLE_ANSWER)
    conn.wait_for_client_end()
    conn.end_output()


@contextlib.contextmanager
def _engine(script: Callable[[PeerConnection], None]) -> Iterator[tuple[EnginePeer, ssl.SSLContext]]:
    certs = engine_certs()
    peer = EnginePeer(script, tls=certs.server_context)
    yield peer, certs.client_context
    peer.join()


@contextlib.asynccontextmanager
async def _client(port: int, client_context: ssl.SSLContext) -> AsyncIterator[Any]:
    docker = Docker(
        url=f"https://127.0.0.1:{port}",
        connector=aiohttp.TCPConnector(ssl=client_context),
        api_version="v1.43",
    )
    try:
        yield docker
    finally:
        await docker.close()
        await docker.connector.close()


async def test_a_response_released_before_its_body_s_end_has_its_connection_closed_at_the_block_s_end() -> None:
    with _engine(_stream_then_close_late) as (engine, client_context):
        async with _client(engine.port, client_context) as docker:
            async with engine_response(docker, "events") as response:
                sock = response.connection.transport.get_extra_info("socket")
                assert await response.content.readany() == b"{}\n"
            assert sock.fileno() == -1


async def test_a_connection_that_ends_abortively_after_the_release_is_logged_and_the_response_stands(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with _engine(_stream_then_reset) as (engine, client_context):
        async with _client(engine.port, client_context) as docker:
            with caplog.at_level(logging.DEBUG, logger="tai42_sandbox_docker.engine_connection"):
                async with engine_response(docker, "events") as response:
                    sock = response.connection.transport.get_extra_info("socket")
                    assert await response.content.readany() == b"{}\n"
            assert sock.fileno() == -1
    [record] = caplog.records
    assert record.levelno == logging.DEBUG
    assert record.getMessage().startswith(_ABORTIVE_END_MESSAGE)


async def test_a_block_its_caller_s_anyio_scope_cancels_ends_once_its_connection_is_closed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # An anyio scope delivers its cancellation again at every wake-up, the wait for the close among them.
    with _engine(_stream_then_reset_late) as (engine, client_context):
        async with _client(engine.port, client_context) as docker:
            with caplog.at_level(logging.DEBUG, logger="tai42_sandbox_docker.engine_connection"):
                with anyio.CancelScope() as scope:
                    async with engine_response(docker, "events") as response:
                        sock = response.connection.transport.get_extra_info("socket")
                        assert await response.content.readany() == b"{}\n"
                        scope.cancel()
                        await anyio.sleep_forever()
            assert scope.cancelled_caught
            assert sock.fileno() == -1
    [record] = caplog.records
    assert record.getMessage().startswith(_ABORTIVE_END_MESSAGE)


async def test_a_block_cancelled_again_while_its_connection_closes_ends_once_it_is_closed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    socks: list[socket.socket] = []
    reading = asyncio.Event()
    closing = threading.Event()
    reset = threading.Event()

    async def read_events(docker: Any) -> None:
        async with engine_response(docker, "events") as response:
            socks.append(response.connection.transport.get_extra_info("socket"))
            assert await response.content.readany() == b"{}\n"
            reading.set()
            await anyio.sleep_forever()

    def reset_once_told() -> None:
        closing.set()
        assert reset.wait(_STEP_TIMEOUT_SECONDS), "the test did not tell the engine to reset"

    with _engine(functools.partial(_stream_then_reset, before_reset=reset_once_told)) as (engine, client_context):
        async with _client(engine.port, client_context) as docker:
            with caplog.at_level(logging.DEBUG, logger="tai42_sandbox_docker.engine_connection"):
                task = asyncio.create_task(read_events(docker))
                try:
                    with anyio.fail_after(_STEP_TIMEOUT_SECONDS):
                        await reading.wait()
                    task.cancel()
                    # The engine holds its reset: the second cancel lands in the wait for the close.
                    assert await asyncio.to_thread(closing.wait, _STEP_TIMEOUT_SECONDS), "the release did not close"
                    assert not task.done()
                    task.cancel()
                    await asyncio.sleep(0)
                finally:
                    reset.set()
                await asyncio.wait([task])
            assert task.cancelled()
            [sock] = socks
            assert sock.fileno() == -1
    [record] = caplog.records
    assert record.getMessage().startswith(_ABORTIVE_END_MESSAGE)


async def test_an_engine_that_never_answers_the_close_is_dropped_at_the_tls_shutdown_timeout_with_a_warning(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(
        loop,
        "create_connection",
        functools.partial(loop.create_connection, ssl_shutdown_timeout=_SSL_SHUTDOWN_TIMEOUT_SECONDS),
    )
    with _engine(_stream_then_never_close) as (engine, client_context):
        async with _client(engine.port, client_context) as docker:
            with caplog.at_level(logging.DEBUG, logger="tai42_sandbox_docker.engine_connection"):
                async with engine_response(docker, "events") as response:
                    sock = response.connection.transport.get_extra_info("socket")
                    assert await response.content.readany() == b"{}\n"
            assert sock.fileno() == -1
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert record.getMessage().startswith(
        "the Docker engine did not answer the close of a connection its response's release closed, "
        "which was dropped once the wait for it timed out: "
    )


async def test_a_response_read_to_its_end_leaves_its_connection_to_the_next_request() -> None:
    # The engine accepts one connection: the second request rides the first's.
    with _engine(_answer_two_requests) as (engine, client_context):
        async with _client(engine.port, client_context) as docker:
            for _ in range(2):
                async with engine_response(docker, "info") as response:
                    assert await response.read() == b"{}"
