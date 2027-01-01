"""Tests for ``fetch_url``: the SSRF-pinned, redirect-safe, size-capped httpx
download that returns ``(bytes, mime)``.

The download is exercised end-to-end against a real loopback server (the pinning
transport connects to a validated address, so an httpx-level mock cannot reach
it). Guard policy is injected per test.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import socket
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpcore
import httpx
import pytest

from tai42_kit.net import fetch_url, url_guard
from tai42_kit.net.fetch_url import _HTTPCORE_TO_HTTPX, PinningTransport, _PinningBackend, unwrap_guard_error
from tai42_kit.net.name_lookup_testing import lookup_answering
from tai42_kit.net.testing import configured_reply_server
from tai42_kit.net.url_guard import UrlGuardError
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from ..loopback import closed_loopback_port
from .conftest import UNPACKED_BYTES, EncodedServer, enable_url_guard, peak_memory_of, record_async_clients


async def test_fetch_url_returns_bytes_and_content_type_when_guard_disabled(
    disable_url_guard: Callable[[], None], local_server: Any
) -> None:
    """With the guard off a plain client is used; the body and the response
    Content-Type are still returned as the ``(bytes, mime)`` tuple."""
    disable_url_guard()
    local_server.configure(body=b"plain body", content_type="application/pdf")
    data, mime = await fetch_url(f"{local_server.base_url}/doc.pdf")
    assert data == b"plain body"
    assert mime == "application/pdf"


async def test_fetch_url_pins_and_captures_mime_under_guard(monkeypatch: pytest.MonkeyPatch, local_server: Any) -> None:
    """With loopback opted in, the guard resolves and pins to 127.0.0.1, the
    download succeeds through the pinning transport, and the response
    Content-Type is captured as the returned mime."""
    enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"])
    local_server.configure(body=b"hello from loopback", content_type="image/png")
    data, mime = await fetch_url(f"{local_server.base_url}/img")
    assert data == b"hello from loopback"
    assert mime == "image/png"
    assert local_server.requests == ["GET"]


@pytest.mark.parametrize("guard_on", [True, False])
async def test_the_fetches_of_one_configuration_on_one_loop_share_one_client(
    monkeypatch: pytest.MonkeyPatch, disable_url_guard: Callable[[], None], local_server: Any, guard_on: bool
) -> None:
    """Every fetch of one guard setting on a loop rides one client, built by the first fetch."""
    if guard_on:
        enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"])
    else:
        disable_url_guard()
    built = record_async_clients(monkeypatch)
    local_server.configure(body=b"shared", content_type="text/plain")
    for _ in range(3):
        assert await fetch_url(f"{local_server.base_url}/doc") == (b"shared", "text/plain")
    assert len(built) == 1


@pytest.mark.parametrize("guard_on", [True, False])
async def test_a_cookie_one_fetch_receives_never_reaches_another_fetch(
    monkeypatch: pytest.MonkeyPatch, disable_url_guard: Callable[[], None], guard_on: bool
) -> None:
    if guard_on:
        enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"])
    else:
        disable_url_guard()
    with configured_reply_server(set_cookie="session=first-caller; Path=/") as server:
        server.configure(body=b"x")
        await fetch_url(f"{server.base_url}/a")
        await fetch_url(f"{server.base_url}/b")
    assert server.received_cookies == [None, None]


@pytest.mark.parametrize("guard_on", [True, False])
async def test_a_cookie_a_redirect_hop_sets_reaches_the_next_hop_of_the_same_fetch(
    monkeypatch: pytest.MonkeyPatch, disable_url_guard: Callable[[], None], redirect_target: Any, guard_on: bool
) -> None:
    if guard_on:
        enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"])
    else:
        disable_url_guard()
    redirect_target.configure(body=b"final")
    with configured_reply_server(set_cookie="hop=1; Path=/") as hop:
        hop.configure(location=f"{redirect_target.base_url}/final")
        assert await fetch_url(f"{hop.base_url}/start") == (b"final", "text/plain")
    assert hop.received_cookies == [None]
    assert redirect_target.received_cookies == ["hop=1"]


@pytest.mark.parametrize("guard_on", [True, False])
async def test_concurrent_held_fetches_past_httpxs_default_pool_size_never_wait_on_each_other(
    monkeypatch: pytest.MonkeyPatch, disable_url_guard: Callable[[], None], guard_on: bool
) -> None:
    """The shared client caps no total connection count, so no fetch waits for another to finish.

    The server answers no request until every fetch holds an open request; a capped pool keeps the
    fetch past the cap waiting for a free connection that never comes, so the fetches fail.
    """
    if guard_on:
        enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"])
    else:
        disable_url_guard()
    httpx_pool_size = inspect.signature(httpx.AsyncClient).parameters["limits"].default.max_connections
    concurrent = httpx_pool_size + 1
    held = 0
    most_held_at_once = 0
    all_held = asyncio.Event()

    async def _answer_once_all_are_held(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal held, most_held_at_once
        await reader.readuntil(b"\r\n\r\n")
        held += 1
        most_held_at_once = max(most_held_at_once, held)
        if held == concurrent:
            all_held.set()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(all_held.wait(), timeout=WAIT_TIMEOUT_S)
        held -= 1
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Type: text/plain\r\n\r\nok")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(_answer_once_all_are_held, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        outcomes = await asyncio.gather(
            *(fetch_url(f"http://127.0.0.1:{port}/held") for _ in range(concurrent)), return_exceptions=True
        )
    finally:
        server.close()
        await server.wait_closed()
    assert outcomes == [(b"ok", "text/plain")] * concurrent
    assert most_held_at_once == concurrent


async def test_fetch_url_without_the_guard_follows_at_most_httpxs_redirect_limit(
    disable_url_guard: Callable[[], None], local_server: Any
) -> None:
    """Without the guard the redirect bound is httpx's own, and breaching it is httpx's error."""
    disable_url_guard()
    local_server.configure(location=f"{local_server.base_url}/loop")
    with pytest.raises(httpx.TooManyRedirects):
        await fetch_url(f"{local_server.base_url}/loop")
    httpx_limit = inspect.signature(httpx.AsyncClient).parameters["max_redirects"].default
    assert len(local_server.requests) == httpx_limit + 1


async def test_fetch_url_blocks_internal_host(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_url_guard(monkeypatch)
    with pytest.raises(UrlGuardError):
        await fetch_url("http://10.0.0.1/doc")


async def test_fetch_url_guards_the_redirect_hop(monkeypatch: pytest.MonkeyPatch, local_server: Any) -> None:
    """The loopback hop is allowed; the redirect to internal space is blocked at
    connect (the pinning backend validates every new connection), so the internal
    target is never reached — only the first hop hit the server."""
    enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"])
    local_server.configure(location="http://10.0.0.1/internal")
    with pytest.raises(UrlGuardError):
        await fetch_url(f"{local_server.base_url}/start")
    assert local_server.requests == ["GET"]


async def test_fetch_url_never_buffers_a_redirect_hop_body(
    monkeypatch: pytest.MonkeyPatch, local_server: Any, redirect_target: Any
) -> None:
    """A redirect body is closed unread, so it can never exhaust memory.

    httpx's own ``follow_redirects`` reads each intermediate body in full before
    chasing ``Location``, which the streaming size cap does not see. ``fetch_url``
    follows hops itself instead; nothing calls ``Response.aread``, and the hop's
    body — here eight times the cap — is never accumulated.
    """
    enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"], max_response_bytes=1024)
    local_server.configure(location=f"{redirect_target.base_url}/final", body=b"x" * 8192)
    redirect_target.configure(body=b"ok", content_type="text/plain")

    buffered: list[int] = []
    original_aread = httpx.Response.aread

    async def _spy(self: httpx.Response) -> bytes:
        content = await original_aread(self)
        buffered.append(len(content))
        return content

    monkeypatch.setattr(httpx.Response, "aread", _spy)

    content, mime = await fetch_url(f"{local_server.base_url}/start")
    assert content == b"ok"
    assert mime == "text/plain"
    assert buffered == []
    assert redirect_target.requests == ["GET"]


async def test_fetch_url_closes_the_unread_redirect_hop(
    monkeypatch: pytest.MonkeyPatch, local_server: Any, redirect_target: Any
) -> None:
    """The redirect hop's connection is released even though its body is never read.

    httpx closes a response for you once its body is streamed to exhaustion, so the
    terminal response would be released with or without an explicit close. A hop is
    deliberately left unread, so nothing releases it but ``fetch_url`` itself.
    """
    enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"])
    local_server.configure(location=f"{redirect_target.base_url}/final", body=b"hop body")
    redirect_target.configure(body=b"ok", content_type="text/plain")

    closed: list[int] = []
    original_aclose = httpx.Response.aclose

    async def _spy(self: httpx.Response) -> None:
        closed.append(self.status_code)
        await original_aclose(self)

    monkeypatch.setattr(httpx.Response, "aclose", _spy)

    content, _ = await fetch_url(f"{local_server.base_url}/start")
    assert content == b"ok"
    assert 302 in closed


async def test_fetch_url_raises_when_redirect_chain_exceeds_max_redirects(
    monkeypatch: pytest.MonkeyPatch, local_server: Any
) -> None:
    """A redirect loop is refused loudly once ``max_redirects`` hops are spent.

    ``max_redirects`` is a guard bound like ``max_response_bytes``, so breaching it
    raises the guard's own error rather than an httpx one.
    """
    enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"], max_redirects=2)
    local_server.configure(location=f"{local_server.base_url}/loop")
    with pytest.raises(UrlGuardError, match="exceeded max_redirects=2"):
        await fetch_url(f"{local_server.base_url}/loop")
    assert local_server.requests == ["GET", "GET", "GET"]


async def test_fetch_url_enforces_size_cap(monkeypatch: pytest.MonkeyPatch, local_server: Any) -> None:
    enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"], max_response_bytes=4)
    local_server.configure(body=b"way too many bytes", content_type="text/plain")
    with pytest.raises(UrlGuardError, match="exceeds max_response_bytes"):
        await fetch_url(f"{local_server.base_url}/big")


async def test_fetch_url_surfaces_guard_error_when_pin_is_blocked(
    monkeypatch: pytest.MonkeyPatch, local_server: Any
) -> None:
    """A guard rejection raised inside the network backend reaches the caller as a
    loud ``UrlGuardError``, and the target is never contacted. The rejection is
    injected via a monkeypatched ``resolve_and_validate``."""
    enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"])

    async def blocked_resolve(host: str) -> str:
        raise UrlGuardError(f"SSRF guard blocked host {host!r}: pinned to non-public address.")

    monkeypatch.setattr(url_guard, "resolve_and_validate", blocked_resolve)
    with pytest.raises(UrlGuardError, match="non-public address"):
        await fetch_url(f"{local_server.base_url}/doc")
    assert local_server.requests == []


@pytest.mark.parametrize(
    ("answers", "reason"), [({}, "cannot resolve host"), ({"example.invalid": []}, "resolved to no addresses")]
)
async def test_fetch_url_reports_a_failed_name_lookup_as_a_connect_error(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, list[str]], reason: str
) -> None:
    """A name with no address is an unreachable server, as it is without the guard, not a refusal of the guard."""
    enable_url_guard(monkeypatch)
    monkeypatch.setattr(socket, "getaddrinfo", lookup_answering(answers))
    with pytest.raises(httpx.ConnectError, match=reason):
        await fetch_url("http://example.invalid/doc")


async def test_fetch_url_reports_what_provoked_a_rejection_as_its_cause(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rejection raised while handling another error reports that error as its cause."""
    enable_url_guard(monkeypatch)

    async def refusing_resolve(host: str) -> str:
        try:
            raise OSError("no route")
        except OSError as exc:
            raise UrlGuardError(f"SSRF guard: refused {host!r}.") from exc

    monkeypatch.setattr(url_guard, "resolve_and_validate", refusing_resolve)

    with pytest.raises(UrlGuardError, match="refused") as ei:
        await fetch_url("http://example.invalid/doc")
    assert isinstance(ei.value.__cause__, OSError)


async def test_fetch_url_refuses_a_compressed_body_before_it_is_unpacked_whole(
    monkeypatch: pytest.MonkeyPatch, unpacking_server: EncodedServer
) -> None:
    enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"], max_response_bytes=1024 * 1024)

    async def _fetch() -> None:
        with pytest.raises(UrlGuardError, match="exceeds max_response_bytes"):
            await fetch_url(f"{unpacking_server.base_url}/packed")

    assert await peak_memory_of(_fetch) < UNPACKED_BYTES // 4


@pytest.mark.parametrize("guard_on", [True, False])
async def test_fetch_url_asks_only_for_the_encodings_it_unpacks_and_returns_the_body_unpacked(
    monkeypatch: pytest.MonkeyPatch,
    disable_url_guard: Callable[[], None],
    unpacking_server: EncodedServer,
    guard_on: bool,
) -> None:
    if guard_on:
        enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"])
    else:
        disable_url_guard()
    content, _ = await fetch_url(f"{unpacking_server.base_url}/packed")
    assert content == bytes(UNPACKED_BYTES)
    assert unpacking_server.accepted == ["gzip, deflate"]


async def test_fetch_url_recovers_a_guard_error_masked_by_a_cleanup_failure(
    monkeypatch: pytest.MonkeyPatch, local_server: Any
) -> None:
    """A failure while closing the response must not hide the guard's rejection.

    The response is closed as the over-cap rejection propagates; an exception raised
    there displaces the rejection, which would otherwise reach the caller as a bare
    teardown error. The rejection is recovered from that exception's chain.
    """
    enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"], max_response_bytes=4)
    local_server.configure(body=b"way too many bytes", content_type="text/plain")

    async def _failing_aclose(self: httpx.Response) -> None:
        raise RuntimeError("connection teardown failed")

    monkeypatch.setattr(httpx.Response, "aclose", _failing_aclose)

    with pytest.raises(UrlGuardError, match="exceeds max_response_bytes"):
        await fetch_url(f"{local_server.base_url}/big")


async def test_fetch_url_raises_on_http_error(monkeypatch: pytest.MonkeyPatch, local_server: Any) -> None:
    """A non-guard transport failure (an HTTP error status) is not swallowed by
    the unwrap path — it propagates as its own error."""
    enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"])
    local_server.configure(body=b"nope", status=404, content_type="text/plain")
    with pytest.raises(httpx.HTTPStatusError, match="404"):
        await fetch_url(f"{local_server.base_url}/missing")


def _exploding_aiter_bytes(self: httpx.Response, chunk_size: int | None = None) -> AsyncIterator[bytes]:
    raise AssertionError("response body iterated before raise_for_status")


async def test_fetch_url_raises_for_status_before_reading_body_under_guard(
    monkeypatch: pytest.MonkeyPatch, local_server: Any
) -> None:
    """On the guarded branch ``raise_for_status`` fires from the stream's headers
    before any body iteration: a 500 raises ``HTTPStatusError`` and the body is
    never consumed — a patched ``aiter_bytes`` that would explode on use is never
    reached."""
    enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"])
    monkeypatch.setattr(httpx.Response, "aiter_bytes", _exploding_aiter_bytes)
    local_server.configure(body=b"error body that must not be read", status=500, content_type="text/plain")
    with pytest.raises(httpx.HTTPStatusError, match="500"):
        await fetch_url(f"{local_server.base_url}/boom")


async def test_fetch_url_over_cap_error_body_raises_http_status_not_guard_error(
    monkeypatch: pytest.MonkeyPatch, local_server: Any
) -> None:
    """An error response whose body would exceed the size cap surfaces as
    ``HTTPStatusError`` — the status is raised before the body is buffered, so the
    cap is never hit and the failure is not misreported as ``UrlGuardError``."""
    enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"], max_response_bytes=4)
    local_server.configure(body=b"error page way over the cap", status=500, content_type="text/plain")
    with pytest.raises(httpx.HTTPStatusError, match="500"):
        await fetch_url(f"{local_server.base_url}/boom")


async def test_fetch_url_raises_for_status_before_reading_body_when_guard_disabled(
    monkeypatch: pytest.MonkeyPatch, disable_url_guard: Callable[[], None], local_server: Any
) -> None:
    """On the guard-disabled branch ``raise_for_status`` also fires before body
    iteration: a 500 raises ``HTTPStatusError`` without the patched, exploding
    ``aiter_bytes`` ever being reached."""
    disable_url_guard()
    monkeypatch.setattr(httpx.Response, "aiter_bytes", _exploding_aiter_bytes)
    local_server.configure(body=b"error body that must not be read", status=500, content_type="text/plain")
    with pytest.raises(httpx.HTTPStatusError, match="500"):
        await fetch_url(f"{local_server.base_url}/boom")


async def test_pinning_backend_delegates_unix_socket_and_sleep() -> None:
    """The pinning backend only intercepts TCP connects (where the SSRF pin
    lives); unix-socket connects and sleeps pass straight through to the wrapped
    backend."""
    calls: dict[str, Any] = {}

    unix_stream = httpcore.AsyncNetworkStream()

    class _FakeWrapped(httpcore.AsyncNetworkBackend):
        async def connect_unix_socket(
            self, path: str, timeout: float | None = None, socket_options: Any = None
        ) -> httpcore.AsyncNetworkStream:
            calls["unix"] = (path, timeout)
            return unix_stream

        async def sleep(self, seconds: float) -> None:
            calls["sleep"] = seconds

    backend = _PinningBackend(_FakeWrapped())
    assert await backend.connect_unix_socket("/tmp/sock", timeout=1.5) is unix_stream
    await backend.sleep(0.25)
    assert calls == {"unix": ("/tmp/sock", 1.5), "sleep": 0.25}


def test_guard_error_unwrapping_finds_the_rejection_down_either_leg() -> None:
    """The rejection is recovered whether it was chained explicitly or displaced.

    An exception that displaces the rejection carries it in ``__context__``; one that
    is raised ``from`` it carries it in ``__cause__``. Both legs are walked, and a
    self-referential chain terminates rather than spinning.
    """
    guard_error = UrlGuardError("SSRF guard: blocked.")

    assert unwrap_guard_error(guard_error) is guard_error

    displaced = RuntimeError("teardown failed")
    displaced.__context__ = guard_error
    assert unwrap_guard_error(displaced) is guard_error

    chained = RuntimeError("mapped by a transport")
    chained.__cause__ = guard_error
    assert unwrap_guard_error(chained) is guard_error

    unrelated = RuntimeError("nothing to do with the guard")
    assert unwrap_guard_error(unrelated) is None

    looped = RuntimeError("loop")
    looped.__context__ = looped
    assert unwrap_guard_error(looped) is None


# -- the pinning transport ------------------------------------------------------


def _record_resolver(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Route every guard resolution to loopback, recording the host it was asked for."""
    hosts: list[str] = []

    async def resolve(host: str) -> str:
        hosts.append(host)
        return "127.0.0.1"

    monkeypatch.setattr(url_guard, "resolve_and_validate", resolve)
    return hosts


async def test_pinning_transport_resolves_every_connection_through_the_guard(
    monkeypatch: pytest.MonkeyPatch, local_server: Any
) -> None:
    """The ``.invalid`` name resolves nowhere, so only a connection pinned by the guard reaches the server."""
    enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"])
    hosts = _record_resolver(monkeypatch)
    local_server.configure(body=b"pinned body")
    port = local_server.base_url.rsplit(":", 1)[1]
    async with httpx.AsyncClient(transport=PinningTransport()) as client:
        response = await client.get(f"http://pinned.invalid:{port}/x")
    assert response.content == b"pinned body"
    assert hosts == ["pinned.invalid"]
    assert local_server.requests == ["GET"]


async def test_pinning_transport_maps_pool_errors_to_httpx_classes(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_url_guard(monkeypatch, allow_cidrs=["127.0.0.0/8"])
    _record_resolver(monkeypatch)
    async with httpx.AsyncClient(transport=PinningTransport()) as client:
        with pytest.raises(httpx.ConnectError) as refused:
            await client.get(f"http://127.0.0.1:{closed_loopback_port()}/x")
        assert isinstance(refused.value.__cause__, httpcore.ConnectError)
        with pytest.raises(httpx.UnsupportedProtocol):
            await client.get("file:///etc/hostname")


async def test_pinning_transport_surfaces_a_guard_rejection_as_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_url_guard(monkeypatch)
    rejection = UrlGuardError("SSRF guard: refused")

    async def refuse(host: str) -> str:
        raise rejection

    monkeypatch.setattr(url_guard, "resolve_and_validate", refuse)
    async with httpx.AsyncClient(transport=PinningTransport()) as client:
        with pytest.raises(UrlGuardError) as raised:
            await client.get("http://refused.invalid/x")
    assert raised.value is rejection


def test_httpcore_exception_table_covers_every_exported_error() -> None:
    """Vendor pin: every exception httpcore exports maps to httpx's class of the same name.

    ``ConnectionNotAvailable`` never leaves the pool (the pool catches it and retries), so it is
    not mapped. An httpcore release exporting a new error class fails here.
    """
    exported = {
        getattr(httpcore, name)
        for name in httpcore.__all__
        if isinstance(getattr(httpcore, name), type) and issubclass(getattr(httpcore, name), Exception)
    }
    exported.discard(httpcore.ConnectionNotAvailable)
    assert exported == set(_HTTPCORE_TO_HTTPX)
    for source, target in _HTTPCORE_TO_HTTPX.items():
        assert target is getattr(httpx, source.__name__)
