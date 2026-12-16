"""Tests for ``guarded_request``: the SSRF-guarded GET/POST with no redirects, a size cap and one total deadline.

Driven against a real loopback server (the pinning transport connects to a validated address, so an
httpx-level mock cannot reach it). Guard policy is injected per test.
"""

from __future__ import annotations

import errno
import http.server
import json
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest

from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.net import (
    GuardedRequestError,
    GuardedRequestTimeoutError,
    GuardedResponse,
    guarded_request,
)
from tai42_kit.net.url_guard import UrlGuardError
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until_blocking

from ..loopback import closed_loopback_port  # noqa: TID252 shared across the suite's packages
from .conftest import enable_url_guard, record_async_clients


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        super().setup()
        server: Any = self.server
        with server.connections_lock:
            server.connections.add(self.connection)

    def finish(self) -> None:
        server: Any = self.server
        try:
            super().finish()
        finally:
            with server.connections_lock:
                server.connections.discard(self.connection)

    def _route(self) -> None:
        server: Any = self.server
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        server.requests.append(
            {
                "method": self.command,
                "path": self.path,
                "body": body,
                "content_type": self.headers.get("Content-Type"),
                "cookie": self.headers.get("Cookie"),
            }
        )
        mode = server.mode
        if mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if mode == "drip":
            self.send_response(200)
            self.send_header("Content-Length", "20")
            self.end_headers()
            self.wfile.flush()
            for _ in range(20):
                if server.stopping.wait(0.2):
                    return
                try:
                    self.wfile.write(b"x")
                    self.wfile.flush()
                except OSError:
                    return
            return
        if mode == "silent":
            server.stopping.wait(3)
            return
        payload: bytes = server.payload
        self.send_response(server.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Echo", "yes")
        if server.set_cookie is not None:
            self.send_header("Set-Cookie", server.set_cookie)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _route
    do_POST = _route
    do_DELETE = _route

    def log_message(self, *args: Any) -> None:
        pass


class _Server:
    def __init__(self, server: Any) -> None:
        self._server = server
        self.base_url = f"http://127.0.0.1:{server.server_address[1]}"

    @property
    def open_connections(self) -> int:
        return _open_connections(self._server)

    @property
    def listening(self) -> bool:
        return self._server.socket.fileno() != -1

    @property
    def requests(self) -> list[dict[str, Any]]:
        return self._server.requests

    def set(
        self, *, mode: str = "plain", payload: bytes = b"{}", status: int = 200, set_cookie: str | None = None
    ) -> None:
        self._server.mode = mode
        self._server.payload = payload
        self._server.status = status
        self._server.set_cookie = set_cookie


@asynccontextmanager
async def _loopback_server() -> AsyncIterator[_Server]:
    """A loopback server whose exit stops it and ends every connection it served, whatever the release does.

    The test loop's kit clients are released first, closing the connections they keep alive; any
    connection still open is then shut, so ``server_close`` joins every handler thread.
    """
    srv: Any = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = False
    srv.connections = set()
    srv.connections_lock = threading.Lock()
    srv.stopping = threading.Event()
    srv.requests = []
    srv.mode = "plain"
    srv.payload = b"{}"
    srv.status = 200
    srv.set_cookie = None
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield _Server(srv)
    finally:
        try:
            await release_loop_bound_resources()
        finally:
            srv.stopping.set()
            srv.shutdown()
            poll_until_blocking(lambda: not thread.is_alive())
            srv.socket.close()  # the listening socket closes before any handler is waited on
            _shut_served_connections(srv)
            poll_until_blocking(lambda: _open_connections(srv) == 0)  # server_close joins handlers unbounded
            srv.server_close()


def _open_connections(srv: Any) -> int:
    """The connections the server's handlers still serve."""
    with srv.connections_lock:
        return len(srv.connections)


def _shut_served_connections(srv: Any) -> None:
    """Shut every connection a handler still serves, so a handler waiting to read the next request ends."""
    with srv.connections_lock:
        for connection in srv.connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError as error:
                if error.errno != errno.ENOTCONN:  # a connection its peer already reset is shut
                    raise


@pytest.fixture
async def server() -> AsyncIterator[_Server]:
    async with _loopback_server() as served:
        yield served


def _allow_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"])


def _chain_text(exc: BaseException) -> str:
    parts: list[str] = []
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        parts.append(f"{type(current).__name__}: {current}")
        current = current.__cause__ or current.__context__
    return "\n".join(parts)


@pytest.mark.parametrize("url", ["https://10.0.0.1/x", "https://192.168.1.10/x", "https://169.254.169.254/latest"])
async def test_private_and_link_local_targets_are_refused(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    enable_url_guard(monkeypatch)
    with pytest.raises(UrlGuardError):
        await guarded_request("GET", url, timeout=2, max_bytes=1024)


async def test_loopback_is_refused_unless_an_allowed_range_admits_it(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    enable_url_guard(monkeypatch)
    with pytest.raises(UrlGuardError):
        await guarded_request("GET", f"{server.base_url}/doc", timeout=2, max_bytes=1024)
    assert server.requests == []
    _allow_loopback(monkeypatch)
    response = await guarded_request("GET", f"{server.base_url}/doc", timeout=WAIT_TIMEOUT_S, max_bytes=1024)
    assert isinstance(response, GuardedResponse)
    assert response.status == 200
    assert response.body == b"{}"
    assert response.headers["x-echo"] == "yes"


@pytest.mark.parametrize("guard_on", [True, False])
async def test_http_on_a_non_loopback_host_is_refused(
    monkeypatch: pytest.MonkeyPatch, disable_url_guard: Callable[[], None], guard_on: bool
) -> None:
    if guard_on:
        enable_url_guard(monkeypatch)
    else:
        disable_url_guard()
    with pytest.raises(UrlGuardError, match="https"):
        await guarded_request("GET", "http://auth.example.com/token", timeout=2, max_bytes=1024)


async def test_a_redirect_is_returned_not_followed(monkeypatch: pytest.MonkeyPatch, server: _Server) -> None:
    _allow_loopback(monkeypatch)
    server.set(mode="redirect")
    response = await guarded_request("GET", f"{server.base_url}/start", timeout=WAIT_TIMEOUT_S, max_bytes=1024)
    assert response.status == 302
    assert response.headers["location"] == "/elsewhere"
    assert [r["path"] for r in server.requests] == ["/start"]


@pytest.mark.parametrize("guard_on", [True, False])
async def test_the_size_cap_raises(
    monkeypatch: pytest.MonkeyPatch, disable_url_guard: Callable[[], None], server: _Server, guard_on: bool
) -> None:
    if guard_on:
        _allow_loopback(monkeypatch)
    else:
        disable_url_guard()
    server.set(payload=b"y" * 5000)
    with pytest.raises(GuardedRequestError, match="1000"):
        await guarded_request("GET", f"{server.base_url}/big", timeout=2, max_bytes=1000)


async def test_a_dripping_server_is_cut_off_at_the_total_deadline(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    _allow_loopback(monkeypatch)
    server.set(mode="drip")
    started = time.monotonic()
    with pytest.raises(GuardedRequestTimeoutError):
        await guarded_request("GET", f"{server.base_url}/drip", timeout=0.6, max_bytes=1024)
    assert time.monotonic() - started >= 0.5


async def test_a_silent_server_gives_the_same_timeout_error(monkeypatch: pytest.MonkeyPatch, server: _Server) -> None:
    _allow_loopback(monkeypatch)
    server.set(mode="silent")
    with pytest.raises(GuardedRequestTimeoutError):
        await guarded_request("GET", f"{server.base_url}/silent", timeout=0.4, max_bytes=1024)


async def test_post_form_and_json_bodies_arrive(monkeypatch: pytest.MonkeyPatch, server: _Server) -> None:
    _allow_loopback(monkeypatch)
    await guarded_request(
        "POST",
        f"{server.base_url}/form",
        form={"grant_type": "refresh_token", "a": "b c"},
        timeout=WAIT_TIMEOUT_S,
        max_bytes=1024,
    )
    await guarded_request(
        "POST", f"{server.base_url}/json", json_body={"jsonrpc": "2.0", "id": 1}, timeout=WAIT_TIMEOUT_S, max_bytes=1024
    )
    form, body = server.requests
    assert form["body"] == b"grant_type=refresh_token&a=b+c"
    assert form["content_type"] == "application/x-www-form-urlencoded"
    assert json.loads(body["body"]) == {"jsonrpc": "2.0", "id": 1}
    assert body["content_type"] == "application/json"


async def test_request_headers_are_sent_and_delete_is_supported(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    _allow_loopback(monkeypatch)
    response = await guarded_request(
        "DELETE",
        f"{server.base_url}/session",
        headers={"Mcp-Session-Id": "s-1"},
        timeout=WAIT_TIMEOUT_S,
        max_bytes=1024,
    )
    assert response.status == 200
    assert server.requests[0]["method"] == "DELETE"


@pytest.mark.parametrize("guard_on", [True, False])
async def test_the_requests_of_one_configuration_on_one_loop_share_one_client(
    monkeypatch: pytest.MonkeyPatch, disable_url_guard: Callable[[], None], server: _Server, guard_on: bool
) -> None:
    """Every request of one guard setting on a loop rides one client, built by the first request."""
    if guard_on:
        _allow_loopback(monkeypatch)
    else:
        disable_url_guard()
    built = record_async_clients(monkeypatch)
    for _ in range(3):
        assert (
            await guarded_request("GET", f"{server.base_url}/doc", timeout=WAIT_TIMEOUT_S, max_bytes=1024)
        ).status == 200
    assert len(built) == 1


@pytest.mark.parametrize("guard_on", [True, False])
async def test_a_cookie_one_request_receives_never_reaches_another_request(
    monkeypatch: pytest.MonkeyPatch, disable_url_guard: Callable[[], None], server: _Server, guard_on: bool
) -> None:
    if guard_on:
        _allow_loopback(monkeypatch)
    else:
        disable_url_guard()
    server.set(set_cookie="session=first-caller; Path=/")
    await guarded_request("GET", f"{server.base_url}/a", timeout=WAIT_TIMEOUT_S, max_bytes=1024)
    await guarded_request("GET", f"{server.base_url}/b", timeout=WAIT_TIMEOUT_S, max_bytes=1024)
    assert [r["cookie"] for r in server.requests] == [None, None]


async def test_form_and_json_together_are_refused() -> None:
    with pytest.raises(ValueError, match="form or json_body"):
        await guarded_request("POST", "https://a.example.com", form={"a": "b"}, json_body={}, timeout=1, max_bytes=1)


async def test_guard_off_keeps_loopback_http_working(disable_url_guard: Callable[[], None], server: _Server) -> None:
    disable_url_guard()
    response = await guarded_request("GET", f"{server.base_url}/doc", timeout=WAIT_TIMEOUT_S, max_bytes=1024)
    assert response.status == 200


async def test_error_text_carries_neither_the_query_nor_the_body(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_loopback(monkeypatch)
    url = f"http://127.0.0.1:{closed_loopback_port()}/token?code=query-secret"
    with pytest.raises(GuardedRequestError) as info:
        await guarded_request("POST", url, form={"client_secret": "body-secret"}, timeout=2, max_bytes=1024)
    text = _chain_text(info.value)
    assert "query-secret" not in text
    assert "body-secret" not in text
    assert "127.0.0.1" in str(info.value)


async def test_refusal_and_timeout_text_carry_no_query(monkeypatch: pytest.MonkeyPatch, server: _Server) -> None:
    _allow_loopback(monkeypatch)
    with pytest.raises(UrlGuardError) as refused:
        await guarded_request("GET", "http://auth.example.com/x?code=query-secret", timeout=1, max_bytes=1)
    assert "query-secret" not in _chain_text(refused.value)
    server.set(mode="silent")
    with pytest.raises(GuardedRequestTimeoutError) as timed_out:
        await guarded_request("GET", f"{server.base_url}/x?code=query-secret", timeout=0.3, max_bytes=1024)
    assert "query-secret" not in _chain_text(timed_out.value)


async def test_the_server_stops_and_ends_its_connections_when_the_release_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_release() -> None:
        raise RuntimeError("release failed")

    async def request_once(target: _Server) -> dict[str, int]:
        response = await guarded_request("GET", f"{target.base_url}/doc", timeout=WAIT_TIMEOUT_S, max_bytes=1024)
        return {"status": response.status, "open_connections": target.open_connections}

    release = release_loop_bound_resources
    _allow_loopback(monkeypatch)
    monkeypatch.setitem(globals(), "release_loop_bound_resources", fail_release)
    served: _Server | None = None
    seen: dict[str, int] = {}
    try:
        with pytest.raises(RuntimeError, match="release failed"):
            async with _loopback_server() as served:
                seen = await request_once(served)
        assert seen == {"status": 200, "open_connections": 1}
        assert served is not None
        assert not served.listening
    finally:
        await release()


def test_the_package_exports_the_functions_not_their_modules() -> None:
    import inspect

    import tai42_kit.net as net

    assert inspect.isfunction(net.guarded_request)
    assert inspect.isfunction(net.fetch_url)
