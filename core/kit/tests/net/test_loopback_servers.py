"""The loopback test servers and the disabled URL guard: a handler is served only inside its block,
the configured server answers every request with its one reply and records each method and cookie,
the routed server answers through its responder and records each request, and the guard is off only
inside its block."""

from __future__ import annotations

import http.server
import os
from typing import Any, override

import httpx
import pytest

from tai42_kit.net import url_guard
from tai42_kit.net.testing import (
    LoopbackServer,
    configured_reply_server,
    loopback_http_server,
    routed_reply_server,
    url_guard_disabled,
)


def test_configured_reply_server_answers_with_its_configured_reply() -> None:
    with configured_reply_server(set_cookie="sid=1") as server:
        assert httpx.get(f"{server.base_url}/a").status_code == 200
        server.configure(body=b'{"ok": true}', status=201, content_type="application/json")
        reply = httpx.post(f"{server.base_url}/b", headers={"Cookie": "sid=1"})
        assert (reply.status_code, reply.json(), reply.headers["Set-Cookie"]) == (201, {"ok": True}, "sid=1")
        server.configure(location="/elsewhere", body=b"moved")
        moved = httpx.delete(f"{server.base_url}/c")
        assert (moved.status_code, moved.headers["Location"], moved.headers["Set-Cookie"], moved.content) == (
            302,
            "/elsewhere",
            "sid=1",
            b"moved",
        )
        assert server.requests == ["GET", "POST", "DELETE"]
        assert server.received_cookies == [None, "sid=1", None]


def test_configured_reply_server_sets_no_cookie_unless_given_one() -> None:
    with configured_reply_server() as server:
        assert "Set-Cookie" not in httpx.get(server.base_url).headers


class _GreetingHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # http.server dispatch name
        server: Any = self.server
        body = server.greeting.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @override
    def log_message(self, format: str, *args: Any) -> None:
        """Keep the per-request log off the test output."""


def test_loopback_http_server_serves_its_handler_with_the_state_given_until_the_block_ends() -> None:
    with loopback_http_server(_GreetingHandler, greeting="hello") as server:
        base_url = LoopbackServer(server).base_url
        assert httpx.get(base_url).text == "hello"
    with pytest.raises(httpx.ConnectError):
        httpx.get(base_url)


def test_routed_reply_server_answers_through_the_current_responder() -> None:
    with routed_reply_server(lambda request: (200, {}, request["path"])) as server:
        assert httpx.get(f"{server.base_url}/first?q=1").text == "/first"
        server.set_responder(lambda request: (404, {"X-Seen": request["body"]}, "gone"))
        reply = httpx.post(f"{server.base_url}/second", content=b"payload")
        assert (reply.status_code, reply.headers["X-Seen"], reply.text) == (404, "payload", "gone")
    first, second = server.requests
    assert (first["method"], first["path"], first["query"]) == ("GET", "/first", {"q": ["1"]})
    assert (second["method"], second["body"]) == ("POST", "payload")


def test_url_guard_disabled_clears_the_guard_variables_inside_the_block_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_URL_GUARD_ENABLED", "true")
    reader = url_guard.url_guard_settings
    with url_guard_disabled():
        assert "TAI_URL_GUARD_ENABLED" not in os.environ
        assert url_guard.url_guard_settings().enabled is False
    assert os.environ["TAI_URL_GUARD_ENABLED"] == "true"
    assert url_guard.url_guard_settings is reader
