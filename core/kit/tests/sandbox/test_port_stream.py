"""PortBackend: HTTP to a port of a session through a relay the session runs, here a process of this host."""

from __future__ import annotations

import asyncio
import hashlib
import os
import socket
import statistics
import sys
import threading
import time
from collections.abc import AsyncIterator, Iterator, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast, override

import httpcore
import pytest
from tai42_contract.sandbox import (
    SandboxError,
    SandboxExecHandle,
    SandboxSessionNotRunningError,
    SandboxStreamChunk,
    SandboxStreamExit,
    SessionSandbox,
)

from tai42_kit.process_existence import process_exists
from tai42_kit.process_testing import kill_process, process_is_gone
from tai42_kit.sandbox import HostExecHandle, HostProcess
from tai42_kit.sandbox.port_stream import PortBackend, PortClosedError
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until, poll_until_blocking

_LARGE = 5_000_000


class _App(BaseHTTPRequestHandler):
    """An HTTP/1.1 server that keeps its connections."""

    protocol_version = "HTTP/1.1"

    @property
    def _app_server(self) -> _AppServer:
        assert isinstance(self.server, _AppServer)
        return self.server

    def do_GET(self) -> None:
        if self.path == "/stream":
            self._stream()
        elif self.path == "/reset":
            self._reset()
        elif self.path == "/close":
            self._answer(b"bye")
            self.close_connection = True
        elif self.path == "/together":
            self._app_server.together.wait(WAIT_TIMEOUT_S)
            self._answer(b"together")
        else:
            self._answer(f"{self.path} {self.headers['Host']}".encode())

    def do_POST(self) -> None:
        if self.path == "/refused":
            # Answered, and the connection closed, with the request's body still on its way.
            self._answer(b"too large", status=413)
            self.close_connection = True
            return
        self._answer(self.rfile.read(int(self.headers["Content-Length"])))

    def _answer(self, body: bytes, *, status: int = 200) -> None:
        head = f"HTTP/1.1 {status} Answered\r\nContent-Length: {len(body)}\r\n\r\n"
        self.wfile.write(head.encode() + body)

    def _stream(self) -> None:
        self.send_response(200)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for part in (b"first", b"second", b"third"):
            self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
            self._app_server.next_part.acquire()
        self.wfile.write(b"0\r\n\r\n")

    def _reset(self) -> None:
        self.wfile.write(b"HTTP/1.1 200 Answered\r\n\r\npart")
        self._app_server.next_part.acquire()
        # A close with no linger resets the connection.
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\1\0\0\0\0\0\0\0")
        self.rfile.close()
        self.connection.close()
        self.close_connection = True

    @override
    def log_message(self, format: str, *args: Any) -> None:
        """Keep the per-request log off the test output."""


class _AppServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _App)
        self.next_part = threading.Semaphore(0)
        self.together = threading.Barrier(2)

    def shutdown_request(self, request: Any) -> None:
        # A connection the handler closed itself is left as it is.
        if request.fileno() != -1:
            super().shutdown_request(request)


@pytest.fixture
def app() -> Iterator[_AppServer]:
    server = _AppServer()
    serving = threading.Thread(target=server.serve_forever, daemon=True)
    serving.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        poll_until_blocking(lambda: not serving.is_alive())


class _Relay(HostExecHandle):
    """A relay's exec, whose process the test can find."""

    def __init__(self, process: HostProcess) -> None:
        super().__init__(process, deadline=None)
        self.pid = process._transport.get_pid()


class _HostSession:
    """The one verb the backend uses, its exec a process of this host, in a directory of the session's own."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self.relays: list[_Relay] = []

    async def exec_start(self, argv: Sequence[str], *, timeout_seconds: float | None) -> SandboxExecHandle:
        assert timeout_seconds is None
        process = await HostProcess.spawn(argv, cwd=str(self._directory), env={"PATH": os.environ["PATH"]}, stdin=True)
        self.relays.append(_Relay(process))
        return self.relays[-1]


class _ScriptedExec(SandboxExecHandle):
    """An exec that gives ``items``, an exception among them raised, and then stays open until it is killed."""

    def __init__(self, *items: SandboxStreamChunk | SandboxStreamExit | Exception, kill: Exception | None = None):
        self._items = items
        self._kill = kill
        self._killed = asyncio.Event()
        self.kills = 0

    async def write_stdin(self, data: bytes) -> None:
        raise SandboxError("the exec takes no input")

    async def close_stdin(self) -> None:
        raise AssertionError("the stream ends its relay by a kill")

    @property
    def output(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        return self._output()

    async def _output(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        for item in self._items:
            if isinstance(item, Exception):
                raise item
            yield item
        await park_until(self._killed)

    async def kill(self) -> None:
        self.kills += 1
        self._killed.set()
        if self._kill is not None:
            raise self._kill


class _ScriptedSession:
    def __init__(self, started: SandboxExecHandle | Exception) -> None:
        self._started = started

    async def exec_start(self, argv: Sequence[str], **_: Any) -> SandboxExecHandle:
        if isinstance(self._started, Exception):
            raise self._started
        return self._started


def _backend(session: object) -> PortBackend:
    return PortBackend(cast(SessionSandbox, session))


def _pool(session: object) -> httpcore.AsyncConnectionPool:
    return httpcore.AsyncConnectionPool(max_connections=None, network_backend=_backend(session))


def _url(app: _AppServer, path: str) -> str:
    return f"http://app.example:{app.server_port}{path}"


_OUT = SandboxStreamChunk(stream="stdout", data=b"+")


@pytest.fixture
def session(tmp_path: Path) -> _HostSession:
    return _HostSession(tmp_path)


async def test_a_request_is_answered_by_the_server_on_the_port(app: _AppServer, session: _HostSession) -> None:
    async with _pool(session) as pool:
        response = await pool.request("GET", _url(app, "/a?x=1"), headers={"Host": "alice.example"})
    assert (response.status, response.content) == (200, b"/a?x=1 alice.example")


async def test_a_body_is_read_as_the_server_streams_it(app: _AppServer, session: _HostSession) -> None:
    async with _pool(session) as pool, pool.stream("GET", _url(app, "/stream")) as response:
        parts = []
        async for part in response.aiter_stream():
            parts.append(part)
            # The server writes the next part only now that this one was read.
            app.next_part.release()
    assert parts == [b"first", b"second", b"third"]


async def test_a_large_body_round_trips_byte_for_byte(app: _AppServer, session: _HostSession) -> None:
    body = os.urandom(_LARGE)
    async with _pool(session) as pool:
        response = await pool.request("POST", _url(app, "/echo"), content=body)
    assert hashlib.sha256(response.content).digest() == hashlib.sha256(body).digest()


async def test_an_answer_given_before_the_body_was_taken_is_read(app: _AppServer, session: _HostSession) -> None:
    async with _pool(session) as pool:
        response = await pool.request(
            "POST", _url(app, "/refused"), headers={"Content-Length": "10"}, content=_after_the_answer(session)
        )
    assert (response.status, response.content) == (413, b"too large")


async def _after_the_answer(session: _HostSession) -> AsyncIterator[bytes]:
    """A request body sent only once the server has answered and closed, its relay ended with the connection."""
    assert await process_is_gone(session.relays[0].pid)
    yield b"0123456789"


async def test_a_closed_port_is_a_connect_error_and_ends_the_relay(session: _HostSession) -> None:
    with socket.socket() as unheard:
        unheard.bind(("127.0.0.1", 0))
        async with _pool(session) as pool:
            with pytest.raises(PortClosedError) as raised:
                await pool.request("GET", f"http://app.example:{unheard.getsockname()[1]}/")
    assert isinstance(raised.value, httpcore.ConnectError)
    [relay] = session.relays
    assert await process_is_gone(relay.pid)


async def test_a_file_of_the_directory_stands_in_for_no_module(
    app: _AppServer, session: _HostSession, tmp_path: Path
) -> None:
    (tmp_path / "socket.py").write_text("raise SystemExit(3)")
    async with _pool(session) as pool:
        assert (await pool.request("GET", _url(app, "/"))).status == 200


async def test_closing_the_stream_ends_the_relay(app: _AppServer, session: _HostSession) -> None:
    stream = await _backend(session).connect_tcp("app.example", app.server_port)
    [relay] = session.relays
    assert process_exists(relay.pid)
    reading = asyncio.create_task(stream.read(1))
    await asyncio.sleep(0)
    await stream.aclose()
    assert await process_is_gone(relay.pid)
    with pytest.raises(httpcore.ReadError):
        await reading
    with pytest.raises(httpcore.WriteError):
        await stream.write(b"late")


async def test_requests_in_turn_share_a_relay_and_requests_side_by_side_do_not(
    app: _AppServer, session: _HostSession
) -> None:
    async with _pool(session) as pool:
        for _ in range(2):
            await pool.request("GET", _url(app, "/"))
        assert len(session.relays) == 1
        # Each is answered only once both have reached the server.
        answers = await asyncio.gather(*(pool.request("GET", _url(app, "/together")) for _ in range(2)))
        assert [answer.content for answer in answers] == [b"together"] * 2
        assert len(session.relays) == 2


async def test_a_kept_connection_whose_relay_was_killed_is_not_reused(app: _AppServer, session: _HostSession) -> None:
    async with _pool(session) as pool:
        await pool.request("GET", _url(app, "/"))
        [kept] = pool.connections
        assert not kept.has_expired()
        kill_process(session.relays[0].pid)
        await poll_until(kept.has_expired)
        assert (await pool.request("GET", _url(app, "/"))).status == 200
        assert len(session.relays) == 2


async def test_a_kept_connection_the_server_closed_is_not_reused(app: _AppServer, session: _HostSession) -> None:
    async with _pool(session) as pool:
        assert (await pool.request("GET", _url(app, "/close"))).content == b"bye"
        [kept] = pool.connections
        await poll_until(kept.has_expired)
        assert (await pool.request("GET", _url(app, "/"))).status == 200
        assert len(session.relays) == 2


async def test_a_connection_dropped_in_the_middle_of_a_body_is_a_read_error(
    app: _AppServer, session: _HostSession
) -> None:
    async with _pool(session) as pool, pool.stream("GET", _url(app, "/reset")) as response:
        body = response.aiter_stream()
        assert await anext(body) == b"part"
        app.next_part.release()
        with pytest.raises(httpcore.ReadError, match="ConnectionResetError"):
            await anext(body)


async def test_a_relay_the_session_does_not_start_is_a_connect_error() -> None:
    refusal = SandboxSessionNotRunningError("one", "asleep")
    with pytest.raises(httpcore.ConnectError, match="asleep") as raised:
        await _backend(_ScriptedSession(refusal)).connect_tcp("app.example", 80)
    assert not isinstance(raised.value, PortClosedError)


async def test_a_relay_that_ends_before_it_connects_says_why_and_is_killed() -> None:
    relay = _ScriptedExec(
        SandboxStreamChunk(stream="stderr", data=b"python3: not found\n"), SandboxStreamExit(exit_code=127)
    )
    with pytest.raises(httpcore.ConnectError, match="status 127: python3: not found") as raised:
        await _backend(_ScriptedSession(relay)).connect_tcp("app.example", 80)
    assert not isinstance(raised.value, PortClosedError)
    assert relay.kills == 1


async def test_a_connection_not_made_in_time_is_a_connect_timeout_and_its_relay_is_killed() -> None:
    relay = _ScriptedExec()
    with pytest.raises(httpcore.ConnectTimeout):
        await _backend(_ScriptedSession(relay)).connect_tcp("app.example", 80, timeout=0.01)
    assert relay.kills == 1


async def test_a_read_past_its_timeout_loses_no_bytes(app: _AppServer, session: _HostSession) -> None:
    stream = await _backend(session).connect_tcp("app.example", app.server_port)
    with pytest.raises(httpcore.ReadTimeout):
        await stream.read(100, timeout=0.01)
    await stream.write(b"GET / HTTP/1.1\r\nHost: a\r\n\r\n")
    assert await stream.read(8) == b"HTTP/1.1"
    assert stream.get_extra_info("is_readable")
    assert await stream.read(100) == b" 200 Answered\r\nContent-Length: 3\r\n\r\n/ a"
    assert not stream.get_extra_info("is_readable")
    await stream.aclose()


async def test_a_relay_lost_by_the_sandbox_is_a_read_error() -> None:
    relay = _ScriptedExec(_OUT, SandboxError("the engine is gone"))
    stream = await _backend(_ScriptedSession(relay)).connect_tcp("app.example", 80)
    with pytest.raises(httpcore.ReadError, match="the engine is gone"):
        await stream.read(1)
    await stream.aclose()


async def test_a_relay_that_cannot_be_ended_is_a_network_error() -> None:
    relay = _ScriptedExec(_OUT, kill=SandboxError("the kill failed"))
    stream = await _backend(_ScriptedSession(relay)).connect_tcp("app.example", 80)
    with pytest.raises(httpcore.NetworkError, match="the kill failed"):
        await stream.aclose()


# The server of the measurement, a process of its own, so that neither path shares the client's interpreter with it.
_ECHO = """
import asyncio

async def serve(reader, writer):
    while head := await reader.readuntil(b"\\r\\n\\r\\n"):
        lengths = [line.split(b":")[1] for line in head.lower().splitlines() if line.startswith(b"content-length")]
        body = await reader.readexactly(int(lengths[0]) if lengths else 0)
        writer.write(b"HTTP/1.1 200 Answered\\r\\nContent-Length: %d\\r\\n\\r\\n" % len(body) + body)
        await writer.drain()

async def main():
    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    print(server.sockets[0].getsockname()[1], flush=True)
    await server.serve_forever()

asyncio.run(main())
"""


@pytest.fixture
async def echo_port() -> AsyncIterator[int]:
    server = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _ECHO, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    assert server.stdout is not None
    try:
        yield int(await server.stdout.readline())
    finally:
        server.kill()
        await asyncio.wait_for(server.communicate(), WAIT_TIMEOUT_S)


async def _milliseconds(pool: httpcore.AsyncConnectionPool, url: str, body: bytes) -> float:
    started = time.perf_counter()
    response = await pool.request("POST", url, content=body)
    taken = (time.perf_counter() - started) * 1000
    assert response.content == body
    return taken


async def test_the_hop_of_the_relay_is_measured_against_the_direct_request(
    echo_port: int, session: _HostSession
) -> None:
    url = f"http://127.0.0.1:{echo_port}/"
    async with httpcore.AsyncConnectionPool() as direct, _pool(session) as relayed:
        for what, body, times in (
            ("first request, the connection opened", b"", 1),
            ("small request on a kept connection", b"small", 200),
            ("5 MB sent and 5 MB answered on a kept connection", os.urandom(_LARGE), 20),
        ):
            # The two paths take turns, so what else the host does weighs on both.
            turns = [
                (await _milliseconds(direct, url, body), await _milliseconds(relayed, url, body)) for _ in range(times)
            ]
            without, through = (statistics.median(path) for path in zip(*turns, strict=True))
            print(f"{what}: direct {without:.2f} ms, relayed {through:.2f} ms")
    assert len(session.relays) == 1
