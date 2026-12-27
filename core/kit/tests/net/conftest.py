"""Fixtures and helpers for the SSRF guard, ``fetch_url`` and media fetch tests: the guard turned on or off,
the clients a request builds, and loopback servers.

A real localhost HTTP server on an ephemeral port drives the pinning download
end to end (the pinning transport connects to a validated address, so an
httpx-level mock cannot exercise it). Ambient ``TAI_URL_GUARD_*`` env is cleared
by the root ``tests/conftest.py`` fixture, so a test's injected policy is the
only input to the guard.
"""

from __future__ import annotations

import gzip
import http.server
import json
import tracemalloc
from collections.abc import Awaitable, Callable, Iterator
from contextlib import ExitStack
from typing import Any

import httpx
import pytest

from tai42_kit.net import url_guard
from tai42_kit.net.testing import (
    ConfiguredReplyServer,
    LoopbackServer,
    configured_reply_server,
    loopback_http_server,
    url_guard_disabled,
)
from tai42_kit.net.url_guard import UrlGuardSettings


def enable_url_guard(monkeypatch: pytest.MonkeyPatch, **fields: Any) -> UrlGuardSettings:
    """Turn the URL guard on for the test with ``fields`` set; returns the settings it reads."""
    settings = UrlGuardSettings(enabled=True, **fields)
    monkeypatch.setattr(url_guard, "url_guard_settings", lambda: settings)
    return settings


@pytest.fixture
def disable_url_guard(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], None]]:
    """Call to turn the URL guard off for the rest of the test.

    The guard is back as it was before the call once the test ends, ahead of the test's ``monkeypatch`` undo.
    """
    with ExitStack() as stack:
        yield lambda: stack.enter_context(url_guard_disabled())


def record_async_clients(monkeypatch: pytest.MonkeyPatch) -> list[httpx.AsyncClient]:
    """Record every ``httpx.AsyncClient`` built from here on."""
    built: list[httpx.AsyncClient] = []
    original_init = httpx.AsyncClient.__init__

    def _init(self: httpx.AsyncClient, *args: Any, **kwargs: Any) -> None:
        original_init(self, *args, **kwargs)
        built.append(self)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", _init)
    return built


@pytest.fixture
def local_server() -> Iterator[ConfiguredReplyServer]:
    """A real localhost HTTP server on an ephemeral port for the download tests."""
    with configured_reply_server() as server:
        yield server


@pytest.fixture
def redirect_target() -> Iterator[ConfiguredReplyServer]:
    """A second loopback server, so a redirect chain has a distinct hop to land on."""
    with configured_reply_server() as server:
        yield server


class _EncodedHandler(http.server.BaseHTTPRequestHandler):
    """Serve the server's one body under its ``Content-Encoding``, whatever the request accepts."""

    def do_GET(self) -> None:  # http.server dispatch name
        server: Any = self.server
        server.accepted.append(self.headers.get("Accept-Encoding"))
        self.send_response(200)
        self.send_header("Content-Encoding", server.encoding)
        self.send_header("Content-Length", str(len(server.body)))
        self.end_headers()
        self.wfile.write(server.body)

    def log_message(self, *args: Any) -> None:  # silence per-request logging
        pass


class EncodedServer(LoopbackServer):
    """A loopback server answering every request with one encoded body."""

    @property
    def accepted(self) -> list[str | None]:
        """Each request's ``Accept-Encoding``, in arrival order."""
        return self._server.accepted


#: The size a compressed body of :func:`unpacking_server` unpacks to; it travels as a few tens of kilobytes.
UNPACKED_BYTES = 32 * 1024 * 1024


@pytest.fixture
def unpacking_server() -> Iterator[EncodedServer]:
    """A server whose small gzip body unpacks to ``UNPACKED_BYTES``."""
    body = gzip.compress(bytes(UNPACKED_BYTES))
    with loopback_http_server(_EncodedHandler, body=body, encoding="gzip", accepted=[]) as server:
        yield EncodedServer(server)


async def peak_memory_of(call: Callable[[], Awaitable[None]]) -> int:
    """The most bytes Python held at once while ``call`` ran, over what it held before."""
    tracemalloc.start()
    try:
        before, _ = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        await call()
        return tracemalloc.get_traced_memory()[1] - before
    finally:
        tracemalloc.stop()


class _OidcHandler(http.server.BaseHTTPRequestHandler):
    """Serve per-path OIDC responses (discovery, JWKS) configured by the test."""

    def do_GET(self) -> None:  # http.server dispatch name
        routes: dict[str, dict[str, Any]] = self.server.routes  # type: ignore[attr-defined]
        self.server.requests.append(self.path)  # type: ignore[attr-defined]
        route = routes.get(self.path)
        if route is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        location = route.get("location")
        if location:
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body: bytes = route["body"]
        self.send_response(route.get("status", 200))
        self.send_header("Content-Type", route.get("content_type", "application/json"))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:  # silence per-request logging
        pass


class _OidcServer(LoopbackServer):
    """A loopback OIDC issuer whose responses each test configures per path."""

    @property
    def requests(self) -> list[str]:
        return self._server.requests

    def set_route(
        self,
        path: str,
        *,
        body: bytes = b"",
        status: int = 200,
        content_type: str = "application/json",
        location: str | None = None,
    ) -> None:
        self._server.routes[path] = {
            "body": body,
            "status": status,
            "content_type": content_type,
            "location": location,
        }

    def set_json(self, path: str, obj: Any) -> None:
        self.set_route(path, body=json.dumps(obj).encode())


@pytest.fixture
def oidc_server() -> Iterator[_OidcServer]:
    """A real loopback OIDC issuer serving test-configured discovery + JWKS."""
    with loopback_http_server(_OidcHandler, routes={}, requests=[]) as server:
        yield _OidcServer(server)
