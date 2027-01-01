"""Loopback HTTP servers and a disabled SSRF guard, for tests that drive a real HTTP client.

A client that cannot be intercepted below its socket (a curl session) is pointed at a server bound
to an ephemeral loopback port; the guard, which refuses loopback targets, is disabled for the
block. The ready-made servers record every request they receive; a test with its own request
handler serves it through :func:`loopback_http_server`.
"""

from __future__ import annotations

import http.server
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, override
from urllib.parse import parse_qs, urlparse

from tai42_kit.net import url_guard

__all__ = [
    "ConfiguredReplyServer",
    "LoopbackServer",
    "RoutedReplyServer",
    "StubReply",
    "StubResponder",
    "configured_reply_server",
    "loopback_http_server",
    "routed_reply_server",
    "url_guard_disabled",
]

_GUARD_ENV_PREFIX = "TAI_URL_GUARD_"
_SERVER_STOP_SECONDS = 5.0

#: What a responder answers a request with: its status, its headers and its body text.
StubReply = tuple[int, dict[str, str], str]
StubResponder = Callable[[dict[str, Any]], StubReply]


@contextmanager
def url_guard_disabled() -> Iterator[None]:
    """Disable the SSRF guard for the block, with every ambient ``TAI_URL_GUARD_*`` variable unset.

    The variables and the settings reader are restored on exit.
    """
    kept_env = {key: value for key, value in os.environ.items() if key.startswith(_GUARD_ENV_PREFIX)}
    kept_reader = url_guard.url_guard_settings
    for key in kept_env:
        del os.environ[key]
    url_guard.url_guard_settings = lambda: url_guard.UrlGuardSettings(enabled=False)
    try:
        yield
    finally:
        url_guard.url_guard_settings = kept_reader
        os.environ.update(kept_env)


@contextmanager
def loopback_http_server(
    handler: type[http.server.BaseHTTPRequestHandler], **state: Any
) -> Iterator[http.server.HTTPServer]:
    """Serve ``handler`` on an ephemeral loopback port from a thread, ``state`` set on the server; stopped on exit."""
    # Bound straight to port 0, so no probe-then-rebind window can race another test for the port.
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    for name, value in state.items():
        setattr(server, name, value)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=_SERVER_STOP_SECONDS)


class LoopbackServer:
    """A started loopback server a test drives: its ``base_url``, and the server whose state its handler reads."""

    def __init__(self, server: http.server.HTTPServer) -> None:
        """Wrap the started ``server``."""
        self.base_url = f"http://127.0.0.1:{server.server_address[1]}"
        self._server: Any = server


class _ConfiguredReplyHandler(http.server.BaseHTTPRequestHandler):
    def _respond(self) -> None:
        server: Any = self.server
        config = server.config
        server.requests.append(self.command)
        server.received_cookies.append(self.headers.get("Cookie"))
        body: bytes = config["body"]
        location = config["location"]
        if location:
            self.send_response(302)
            self.send_header("Location", location)
        else:
            self.send_response(config["status"])
            self.send_header("Content-Type", config["content_type"])
        self.send_header("Content-Length", str(len(body)))
        if server.set_cookie is not None:
            self.send_header("Set-Cookie", server.set_cookie)
        self.end_headers()
        self.wfile.write(body)

    do_GET = _respond
    do_POST = _respond
    do_DELETE = _respond

    @override
    def log_message(self, format: str, *args: Any) -> None:
        """Keep the per-request log off the test output."""


class ConfiguredReplyServer(LoopbackServer):
    """A loopback server answering every request with the one reply ``configure`` set.

    ``requests`` holds each request's method and ``received_cookies`` the ``Cookie`` header each
    carried (``None`` for none), in arrival order.
    """

    @property
    def requests(self) -> list[str]:
        """Each request's method, in arrival order."""
        return self._server.requests

    @property
    def received_cookies(self) -> list[str | None]:
        """Each request's ``Cookie`` header, in arrival order."""
        return self._server.received_cookies

    def configure(
        self, *, body: bytes = b"", status: int = 200, content_type: str = "text/plain", location: str | None = None
    ) -> None:
        """Answer with ``body`` under ``status`` and ``content_type``; with ``location`` set, under a 302 to it."""
        self._server.config = {"body": body, "status": status, "content_type": content_type, "location": location}


@contextmanager
def configured_reply_server(set_cookie: str | None = None) -> Iterator[ConfiguredReplyServer]:
    """A started :class:`ConfiguredReplyServer` answering an empty 200 until configured, stopped on exit.

    With ``set_cookie``, every reply, a redirect included, carries it as a ``Set-Cookie`` header.
    """
    config = {"body": b"", "status": 200, "content_type": "text/plain", "location": None}
    with loopback_http_server(
        _ConfiguredReplyHandler, config=config, requests=[], received_cookies=[], set_cookie=set_cookie
    ) as server:
        yield ConfiguredReplyServer(server)


class _RoutedReplyHandler(http.server.BaseHTTPRequestHandler):
    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else ""
        parsed = urlparse(self.path)
        request = {
            "method": self.command,
            "path": parsed.path,
            "query": parse_qs(parsed.query),
            "headers": {key.lower(): value for key, value in self.headers.items()},
            "body": body,
        }
        server: Any = self.server
        server.requests.append(request)
        status, headers, reply_body = server.responder(request)
        data = reply_body.encode()
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        if not any(key.lower() == "content-length" for key in headers):
            self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = _handle
    do_POST = _handle
    do_DELETE = _handle

    @override
    def log_message(self, format: str, *args: Any) -> None:
        """Keep the per-request log off the test output."""


class RoutedReplyServer(LoopbackServer):
    """A loopback server answering each request with what the current responder returns for it.

    ``requests`` holds each request as its method, path, parsed query, lower-cased headers and
    body text, so a responder and a test can route by any of them or by count.
    """

    @property
    def requests(self) -> list[dict[str, Any]]:
        """Each request received, in arrival order."""
        return self._server.requests

    def set_responder(self, responder: StubResponder) -> None:
        """Answer every later request through ``responder``."""
        self._server.responder = responder


@contextmanager
def routed_reply_server(default_responder: StubResponder) -> Iterator[RoutedReplyServer]:
    """A started :class:`RoutedReplyServer` answering through ``default_responder`` until another is set."""
    with loopback_http_server(_RoutedReplyHandler, responder=default_responder, requests=[]) as server:
        yield RoutedReplyServer(server)
