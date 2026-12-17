"""The release of an engine response: a connection the release closes is closed once the block ends."""

from __future__ import annotations

import contextlib
import logging
import socket
import ssl
import struct
import threading
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import aiohttp  # pyright: ignore[reportMissingImports]
import pytest
from aiodocker import Docker  # pyright: ignore[reportMissingImports]

from tai42_sandbox_docker.engine_connection import engine_response

from .attach.engine_peer import engine_certs

# How long the engine takes to answer the client's close_notify with its own: a close that ends
# before it was waited for.
_CLOSE_NOTIFY_DELAY_SECONDS = 0.5
_PEER_TIMEOUT_SECONDS = 20

_STREAM_HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n"
_EVENT_CHUNK = b"3\r\n{}\n\r\n"
_WHOLE_ANSWER = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"


class _StreamingEngine:
    """An mTLS engine on a real socket that accepts one connection and answers each request on it by ``answer``.

    After the client's close_notify it waits before sending its own, as a busy engine does, or (``reset``) resets
    the connection instead.
    """

    def __init__(self, server_context: ssl.SSLContext, answer: bytes, *, reset: bool = False) -> None:
        self._server_context = server_context
        self._answer = answer
        self._reset = reset
        self._listener = socket.socket()
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(1)
        self._listener.settimeout(_PEER_TIMEOUT_SECONDS)
        self.port = self._listener.getsockname()[1]
        self.error: BaseException | None = None
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def join(self) -> None:
        self._thread.join(_PEER_TIMEOUT_SECONDS)
        assert not self._thread.is_alive(), "the fake engine did not finish"
        self._listener.close()
        if self.error is not None:
            raise self.error

    def _serve(self) -> None:
        try:
            raw, _ = self._listener.accept()
            raw.settimeout(_PEER_TIMEOUT_SECONDS)
            sock = self._server_context.wrap_socket(raw, server_side=True)
            data = b""
            while chunk := sock.recv(4096):
                data += chunk
                while b"\r\n\r\n" in data:
                    _, _, data = data.partition(b"\r\n\r\n")
                    sock.sendall(self._answer)
            if self._reset:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                sock.close()
                return
            time.sleep(_CLOSE_NOTIFY_DELAY_SECONDS)
            with contextlib.suppress(OSError):
                sock = sock.unwrap()
            sock.close()
        except BaseException as exc:
            self.error = exc


@contextlib.contextmanager
def _engine(answer: bytes, *, reset: bool = False) -> Iterator[tuple[_StreamingEngine, ssl.SSLContext]]:
    certs = engine_certs()
    engine = _StreamingEngine(certs.server_context, answer, reset=reset)
    yield engine, certs.client_context
    engine.join()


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
    with _engine(_STREAM_HEAD + _EVENT_CHUNK) as (engine, client_context):
        async with _client(engine.port, client_context) as docker:
            async with engine_response(docker, "events") as response:
                sock = response.connection.transport.get_extra_info("socket")
                assert await response.content.readany() == b"{}\n"
            assert sock.fileno() == -1


async def test_a_connection_that_closes_under_an_error_after_the_release_is_logged_and_the_response_stands(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with _engine(_STREAM_HEAD + _EVENT_CHUNK, reset=True) as (engine, client_context):
        async with _client(engine.port, client_context) as docker:
            with caplog.at_level(logging.WARNING, logger="tai42_sandbox_docker.engine_connection"):
                async with engine_response(docker, "events") as response:
                    sock = response.connection.transport.get_extra_info("socket")
                    assert await response.content.readany() == b"{}\n"
            assert sock.fileno() == -1
    [record] = caplog.records
    assert record.getMessage().startswith(
        "a connection to the Docker engine closed under an error after its response's release: "
    )


async def test_a_response_read_to_its_end_leaves_its_connection_to_the_next_request() -> None:
    # The engine accepts one connection: the second request rides the first's.
    with _engine(_WHOLE_ANSWER) as (engine, client_context):
        async with _client(engine.port, client_context) as docker:
            for _ in range(2):
                async with engine_response(docker, "info") as response:
                    assert await response.read() == b"{}"
