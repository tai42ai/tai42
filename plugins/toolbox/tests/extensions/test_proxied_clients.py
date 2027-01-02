"""Ordinary HTTP clients inside a proxied tool, over every kind of proxy, on both event loops."""

import asyncio
import http.client
import socket
import ssl
import urllib.request
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import httpx
import pytest
import requests
import trustme
import uvloop

from tai42_toolbox.extensions.proxy import proxy

from ._proxy_support import _HangingProxy, _settings, _Site, _TunnelProxy, reaches_the_proxy_over_ipv6

# These kinds are given the site's name; the other two an address looked up here.
NAMED = ["http", "https", "socks4a", "socks5h"]
ADDRESSED = ["socks4", "socks5"]
# A name no lookup answers: a client that reaches it was led there by the proxy.
UNKNOWN = "site.example"
BODY = b"hello from the site" * 20_000


@pytest.fixture
def ca(tmp_path, monkeypatch) -> trustme.CA:
    """A certificate authority the process trusts for the test."""
    ca = trustme.CA()
    ca_file = tmp_path / "trustme-ca.pem"
    ca_file.write_bytes(ca.cert_pem.bytes())
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
    monkeypatch.setenv("SSL_CERT_DIR", "")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(ca_file))
    return ca


@pytest.fixture(params=["http", "https"])
def site(request, ca) -> Iterator[tuple[str, _Site]]:
    cert = ca.issue_cert(UNKNOWN, "localhost") if request.param == "https" else None
    with _Site(cert) as site:
        yield request.param, site


@pytest.fixture(params=[asyncio.new_event_loop, uvloop.new_event_loop], ids=["asyncio", "uvloop"])
def loop_factory(request) -> Callable[[], asyncio.AbstractEventLoop]:
    return request.param


def _proxy_of(scheme: str, site: _Site, ca: trustme.CA) -> _TunnelProxy:
    return _TunnelProxy(scheme, site.port, ca.issue_cert("127.0.0.1") if scheme == "https" else None)


def _call(tool: Callable[..., object], proxy_url: str, monkeypatch, loop_factory=None) -> Any:
    _settings(monkeypatch, pool=[proxy_url], connect_timeout=10)
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        return runner.run(proxy(tool, "tool", "desc")())


def _urllib(url: str) -> bytes:
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=10) as response:
        return response.read()


def _http_client(url: str) -> bytes:
    scheme, _, rest = url.partition("://")
    kind = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    connection = kind(rest.removesuffix("/"), timeout=10)
    connection.request("GET", "/")
    body = connection.getresponse().read()
    connection.close()
    return body


def _requests(url: str) -> bytes:
    return requests.get(url, timeout=10).content


def _httpx(url: str) -> bytes:
    with httpx.Client(verify=ssl.create_default_context(), trust_env=False, timeout=10) as client:
        return client.get(url).content


@pytest.mark.parametrize("fetch", [_urllib, _http_client, _requests, _httpx])
@pytest.mark.parametrize("scheme", NAMED)
def test_blocking_client_leaves_the_name_to_the_proxy(scheme, fetch, site, ca, monkeypatch):
    kind, target = site
    with _proxy_of(scheme, target, ca) as tunnel:
        assert _call(lambda: fetch(f"{kind}://{UNKNOWN}:{target.port}/"), tunnel.url(), monkeypatch) == BODY
    assert tunnel.targets == [(UNKNOWN, target.port)]


async def _async_httpx(url: str) -> bytes:
    async with httpx.AsyncClient(verify=ssl.create_default_context(), trust_env=False, timeout=10) as client:
        return (await client.get(url)).content


async def _streams(url: str) -> bytes:
    scheme, _, authority = url.removesuffix("/").partition("://")
    host, _, port = authority.partition(":")
    context = ssl.create_default_context() if scheme == "https" else None
    reader, writer = await asyncio.open_connection(host, int(port), ssl=context)
    writer.write(f"GET / HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
    await reader.readuntil(b"\r\n\r\n")
    body = await reader.readexactly(len(BODY))
    writer.close()
    return body


@pytest.mark.parametrize("fetch", [_async_httpx, _streams])
@pytest.mark.parametrize("scheme", NAMED)
def test_async_client_leaves_the_name_to_the_proxy(scheme, fetch, site, ca, loop_factory, monkeypatch):
    kind, target = site

    async def tool() -> bytes:
        return await fetch(f"{kind}://{UNKNOWN}:{target.port}/")

    with _proxy_of(scheme, target, ca) as tunnel:
        assert _call(tool, tunnel.url(), monkeypatch, loop_factory) == BODY
    assert tunnel.targets == [(UNKNOWN, target.port)]


@reaches_the_proxy_over_ipv6
@pytest.mark.parametrize("fetch", [_httpx, _async_httpx])
@pytest.mark.parametrize("scheme", ADDRESSED)
def test_a_proxy_that_takes_addresses_is_given_one(scheme, fetch, site, ca, loop_factory, monkeypatch):
    kind, target = site

    def tool() -> bytes | Awaitable[bytes]:
        return fetch(f"{kind}://localhost:{target.port}/")

    with _proxy_of(scheme, target, ca) as tunnel:
        assert _call(tool, tunnel.url(), monkeypatch, loop_factory) == BODY
    assert tunnel.targets[-1] in [("127.0.0.1", target.port), ("::1", target.port)]


@pytest.mark.parametrize("scheme", ["http", "https", "socks5h"])
def test_the_proxy_receives_the_sign_in_the_address_stands_for(scheme, ca, monkeypatch):
    with _Site() as target, _proxy_of(scheme, target, ca) as tunnel:
        url = tunnel.url("us%40er:p%40ss@")
        assert _call(lambda: _urllib(f"http://{UNKNOWN}/"), url, monkeypatch) == BODY
    assert tunnel.sign_ins == ["us@er:p@ss"]


def test_a_failed_tunnel_reaches_the_async_client_as_an_error(loop_factory, monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]

    async def tool() -> bytes:
        return await _streams(f"http://{UNKNOWN}:80/")

    with pytest.raises(ConnectionRefusedError):
        _call(tool, f"http://127.0.0.1:{port}", monkeypatch, loop_factory)


def test_a_cancelled_async_connect_ends_at_once_and_the_loop_serves_meanwhile(loop_factory, monkeypatch):
    async def tool() -> tuple[int, float]:
        loop = asyncio.get_running_loop()
        connecting = asyncio.ensure_future(_streams(f"http://{UNKNOWN}:80/"))
        ticks = 0
        for _ in range(10):
            await asyncio.sleep(0.02)
            ticks += 1
        assert not connecting.done()
        started = loop.time()
        connecting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await connecting
        # The worker thread is let go too: the loop's executor ends without waiting out the proxy.
        await loop.shutdown_default_executor()
        return ticks, loop.time() - started

    with _HangingProxy() as server:
        ticks, waited = _call(tool, f"http://127.0.0.1:{server.port}", monkeypatch, loop_factory)
    assert ticks == 10
    assert waited < 2
