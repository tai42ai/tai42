"""Tests of the ``request`` tool's execution helper: what it sends, where it connects, and how it reads the answer.

The paths shared with every request are also exercised end-to-end through the ``request`` tool in
``test_request`` and ``test_url_guard``. The raw loopback server here answers with bytes a stock
HTTP server does not produce: HTTP/2 frames, a body that never ends, a proxy's tunnel."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import socket
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from tai42_kit.net import url_guard
from tai42_kit.net.url_guard import UrlGuardError, UrlGuardSettings

from tai42_toolbox._internal.tools.http_client import perform_request

_OK = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nok"

type Answer = Callable[[socket.socket], None]


@contextlib.contextmanager
def _raw_server(answer: Answer) -> Iterator[int]:
    """Serve each connection with ``answer`` from its own thread; yields the loopback port."""
    listener = socket.create_server(("127.0.0.1", 0))

    def handle(conn: socket.socket) -> None:
        conn.settimeout(5)
        with conn, contextlib.suppress(OSError):
            answer(conn)

    def accept() -> None:
        with contextlib.suppress(OSError):
            while True:
                conn, _ = listener.accept()
                threading.Thread(target=handle, args=(conn,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    try:
        yield listener.getsockname()[1]
    finally:
        listener.shutdown(socket.SHUT_RDWR)
        listener.close()


def _guard_on(monkeypatch: pytest.MonkeyPatch, **settings: Any) -> None:
    configured = UrlGuardSettings(enabled=True, allow_cidrs=["127.0.0.0/8"], **settings)
    monkeypatch.setattr(url_guard, "url_guard_settings", lambda: configured)


def _resolve_names(monkeypatch: pytest.MonkeyPatch, addresses: dict[str, str]) -> None:
    async def resolve(host: str) -> str:
        return addresses[host]

    monkeypatch.setattr(url_guard, "resolve_and_validate", resolve)


def test_missing_extra_raises_install_hint(
    force_missing_import: Callable[[str, list[str]], None],
) -> None:
    force_missing_import("curl_cffi", ["tai42_toolbox._internal.tools.http_client", "tai42_kit.clients.impl.curl"])
    with pytest.raises(ImportError, match=r"tai42-toolbox\[http\]"):
        importlib.import_module("tai42_toolbox._internal.tools.http_client")


# --- the protocol version -----------------------------------------------------------------


def _answer_http1(conn: socket.socket) -> None:
    conn.recv(65536)
    conn.sendall(_OK)


def _answer_http2(conn: socket.socket) -> None:
    conn.recv(65536)
    empty_settings = b"\x00\x00\x00\x04\x00\x00\x00\x00\x00"
    # HEADERS on stream 1 with END_HEADERS and END_STREAM; 0x88 is the indexed ``:status: 200``.
    conn.sendall(empty_settings + b"\x00\x00\x01\x01\x05\x00\x00\x00\x01\x88")
    conn.recv(65536)


@pytest.mark.usefixtures("curl_app")
@pytest.mark.parametrize(
    ("answer", "asked", "reported"),
    [(_answer_http1, "v1", "HTTP/1.1"), (_answer_http2, "v2_prior_knowledge", "HTTP/2")],
)
def test_http_version_is_the_protocol_version(answer: Answer, asked: str, reported: str) -> None:
    with _raw_server(answer) as port:
        result = asyncio.run(perform_request(f"http://127.0.0.1:{port}/", request_params={"http_version": asked}))
    assert result["status_code"] == 200
    assert result["http_version"] == reported


# --- the size cap -------------------------------------------------------------------------


def _endless_then_ok(streaming: threading.Event, hung_up: threading.Event) -> Answer:
    """Answer ``/endless`` with a slow body that never ends, and any other path with ``ok``."""

    def answer(conn: socket.socket) -> None:
        if not conn.recv(65536).startswith(b"GET /endless "):
            conn.sendall(_OK)
            return
        conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
        try:
            while True:
                conn.sendall(b"5\r\nabcde\r\n")
                streaming.set()
                time.sleep(0.02)
        except OSError:
            hung_up.set()

    return answer


# The session has a single transfer handle, so a second call answers only when the first gave its handle back.
_KEYED: dict[str, Any] = {"session_key": "k", "session_params": {"max_clients": 1}}


@pytest.mark.usefixtures("curl_app")
def test_an_over_cap_body_ends_the_transfer_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _guard_on(monkeypatch, max_response_bytes=4)
    hung_up = threading.Event()

    async def cut_then_call(base_url: str) -> dict[str, Any]:
        async with asyncio.timeout(2):
            with pytest.raises(UrlGuardError, match="exceeds max_response_bytes"):
                await perform_request(f"{base_url}/endless", **_KEYED)
            assert await asyncio.to_thread(hung_up.wait, 2)
            return await perform_request(f"{base_url}/", **_KEYED)

    with _raw_server(_endless_then_ok(threading.Event(), hung_up)) as port:
        assert asyncio.run(cut_then_call(f"http://127.0.0.1:{port}"))["text"] == "ok"


@pytest.mark.usefixtures("curl_app")
@pytest.mark.parametrize("guarded", [True, False])
def test_a_call_cancelled_in_its_body_ends_the_transfer_at_once(monkeypatch: pytest.MonkeyPatch, guarded: bool) -> None:
    if guarded:
        _guard_on(monkeypatch)
    streaming, hung_up = threading.Event(), threading.Event()

    async def cancel_then_call(base_url: str) -> dict[str, Any]:
        cancelled = asyncio.create_task(perform_request(f"{base_url}/endless", **_KEYED))
        assert await asyncio.to_thread(streaming.wait, 5)
        await asyncio.sleep(0.1)
        async with asyncio.timeout(2):
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            assert await asyncio.to_thread(hung_up.wait, 2)
            return await perform_request(f"{base_url}/", **_KEYED)

    with _raw_server(_endless_then_ok(streaming, hung_up)) as port:
        assert asyncio.run(cancel_then_call(f"http://127.0.0.1:{port}"))["text"] == "ok"


# --- decoding -----------------------------------------------------------------------------


@pytest.mark.usefixtures("curl_app")
@pytest.mark.parametrize("guarded", [True, False])
@pytest.mark.parametrize(
    "content_type",
    ['text/plain; charset="iso-8859-1"', "text/plain; Charset=ISO-8859-1", "text/plain; charset=iso-8859-1"],
)
def test_the_declared_charset_decodes_the_body(
    monkeypatch: pytest.MonkeyPatch, local_server: Any, content_type: str, guarded: bool
) -> None:
    if guarded:
        _guard_on(monkeypatch)
    local_server.configure(body="café".encode("iso-8859-1"), content_type=content_type)
    result = asyncio.run(perform_request(f"{local_server.base_url}/"))
    assert result["text"] == "café"
    assert {result[field].lower() for field in ("encoding", "charset", "charset_encoding")} == {"iso-8859-1"}


@pytest.mark.usefixtures("curl_app")
@pytest.mark.parametrize("guarded", [True, False])
@pytest.mark.parametrize("charset", ["undefined", "idna", "windows-949", "hex"])
def test_a_charset_that_cannot_decode_is_passed_over(
    monkeypatch: pytest.MonkeyPatch, local_server: Any, charset: str, guarded: bool
) -> None:
    if guarded:
        _guard_on(monkeypatch)
    local_server.configure(body=b"ok \xb0\xa1", content_type=f"text/plain; charset={charset}")
    result = asyncio.run(perform_request(f"{local_server.base_url}/"))
    assert result["status_code"] == 200
    assert result["text"] == "ok \ufffd\ufffd"
    assert result["content"] == b"ok \xb0\xa1"


# --- http and https only ------------------------------------------------------------------


@pytest.mark.usefixtures("curl_app")
@pytest.mark.parametrize("guarded", [True, False])
@pytest.mark.parametrize(
    ("url", "session_params"),
    [
        ("file:///etc/hostname", None),
        ("FILE:///etc/hostname", None),
        ("ftp://127.0.0.1/x", None),
        ("wss://127.0.0.1/x", None),
        ("hostname", {"base_url": "file://localhost/etc/"}),
    ],
)
def test_an_address_that_is_not_http_is_refused(
    monkeypatch: pytest.MonkeyPatch, url: str, session_params: dict[str, Any] | None, guarded: bool
) -> None:
    if guarded:
        _guard_on(monkeypatch)
    with pytest.raises(ValueError, match="only http and https"):
        asyncio.run(perform_request(url, session_params=session_params))


@pytest.mark.usefixtures("curl_app")
def test_a_redirect_to_an_address_that_is_not_http_is_refused(local_server: Any) -> None:
    from curl_cffi.requests.exceptions import InvalidSchema

    local_server.configure(location="ftp://127.0.0.1/x")
    with pytest.raises(InvalidSchema):
        asyncio.run(perform_request(f"{local_server.base_url}/"))


@pytest.mark.usefixtures("curl_app")
def test_a_redirect_is_followed_without_the_guard() -> None:
    def answer(conn: socket.socket) -> None:
        if conn.recv(65536).startswith(b"GET /start "):
            conn.sendall(b"HTTP/1.1 302 Found\r\nLocation: /end\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        else:
            conn.sendall(_OK)

    with _raw_server(answer) as port:
        base_url = f"http://127.0.0.1:{port}"
        result = asyncio.run(perform_request(f"{base_url}/start"))
    assert (result["url"], result["text"], result["redirect_count"]) == (f"{base_url}/end", "ok", 1)
    assert result["history"] == [f"{base_url}/start"]


@pytest.mark.usefixtures("curl_app")
@pytest.mark.parametrize("guarded", [True, False])
def test_a_path_is_requested_under_the_session_base_url(
    monkeypatch: pytest.MonkeyPatch, local_server: Any, guarded: bool
) -> None:
    if guarded:
        _guard_on(monkeypatch)
    result = asyncio.run(perform_request("/data", session_params={"base_url": local_server.base_url}))
    assert result["url"] == f"{local_server.base_url}/data"


# --- the checked address is the one reached -----------------------------------------------


@pytest.mark.usefixtures("curl_app")
@pytest.mark.parametrize("address", ["203.0.113.7", "2001:db8::7"])
@pytest.mark.parametrize("given_in", ["session_params", "request_params"])
def test_a_proxy_is_told_the_checked_address(monkeypatch: pytest.MonkeyPatch, given_in: str, address: str) -> None:
    _guard_on(monkeypatch)
    _resolve_names(monkeypatch, {"dest.example": address, "proxy.example": "127.0.0.1"})
    received: list[bytes] = []

    def tunnel(conn: socket.socket) -> None:
        received.append(conn.recv(65536))
        conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        received.append(conn.recv(65536))
        conn.sendall(_OK)

    with _raw_server(tunnel) as port:
        params: dict[str, Any] = {given_in: {"proxy": f"http://proxy.example:{port}"}}
        result = asyncio.run(perform_request("http://dest.example/x", **params))

    assert result["text"] == "ok"
    opened, sent = received
    target = f"[{address}]" if ":" in address else address
    assert opened.startswith(f"CONNECT {target}:80 HTTP/1.1\r\n".encode())
    assert b"dest.example" not in opened
    assert sent.startswith(b"GET /x HTTP/1.1\r\n")
    assert b"Host: dest.example\r\n" in sent


@pytest.mark.usefixtures("curl_app")
def test_tls_through_a_proxy_names_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    from curl_cffi.requests.exceptions import RequestException

    _guard_on(monkeypatch)
    _resolve_names(monkeypatch, {"dest.example": "203.0.113.7", "127.0.0.1": "127.0.0.1"})
    received: list[bytes] = []

    def tunnel(conn: socket.socket) -> None:
        received.append(conn.recv(65536))
        conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        received.append(conn.recv(65536))

    with _raw_server(tunnel) as port, pytest.raises(RequestException):
        asyncio.run(perform_request("https://dest.example/", request_params={"proxy": f"http://127.0.0.1:{port}"}))

    opened, client_hello = received[:2]
    assert opened.startswith(b"CONNECT 203.0.113.7:443 HTTP/1.1\r\n")
    assert b"dest.example" in client_hello


@pytest.mark.usefixtures("curl_app")
@pytest.mark.parametrize(
    ("host", "encoded"),
    [("bücher.invalid", "xn--bcher-kva.invalid"), ("straße.invalid", "xn--strae-oqa.invalid")],
)
def test_a_host_with_non_english_letters_is_held_to_its_checked_address(
    monkeypatch: pytest.MonkeyPatch, host: str, encoded: str
) -> None:
    # The names resolve in no DNS, so an answer at all proves the checked address was used.
    _guard_on(monkeypatch)
    _resolve_names(monkeypatch, {encoded: "127.0.0.1"})
    received: list[bytes] = []

    def answer(conn: socket.socket) -> None:
        received.append(conn.recv(65536))
        conn.sendall(_OK)

    with _raw_server(answer) as port:
        result = asyncio.run(perform_request(f"http://{host}:{port}/"))
        assert result["status_code"] == 200
        assert f"Host: {encoded}:{port}\r\n".encode() in received[0]


@pytest.mark.usefixtures("curl_app")
def test_a_proxy_host_with_non_english_letters_is_held_to_its_checked_address(monkeypatch: pytest.MonkeyPatch) -> None:
    _guard_on(monkeypatch)
    _resolve_names(monkeypatch, {"dest.example": "203.0.113.7", "xn--bcher-kva.invalid": "127.0.0.1"})

    def tunnel(conn: socket.socket) -> None:
        conn.recv(65536)
        conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        conn.recv(65536)
        conn.sendall(_OK)

    with _raw_server(tunnel) as port:
        result = asyncio.run(
            perform_request("http://dest.example/", session_params={"proxy": f"http://bücher.invalid:{port}"})
        )
    assert result["status_code"] == 200


# --- cookies ------------------------------------------------------------------------------


@pytest.mark.usefixtures("curl_app")
@pytest.mark.parametrize("guarded", [True, False])
def test_clearing_keeps_the_cookies_this_call_gave(
    monkeypatch: pytest.MonkeyPatch, local_server: Any, guarded: bool
) -> None:
    if guarded:
        _guard_on(monkeypatch)
    given = {"cookies": {"login": "mine"}}

    async def two_calls() -> None:
        await perform_request(f"{local_server.base_url}/", session_key="k", session_params=given)
        await perform_request(f"{local_server.base_url}/", session_key="k", session_params=given)

    asyncio.run(two_calls())
    # The first answer's own cookie is cleared before the second request; the given one is sent again.
    assert local_server.received_cookies == ["login=mine", "login=mine"]
