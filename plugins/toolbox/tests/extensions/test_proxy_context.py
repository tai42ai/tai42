"""Proxy dispatcher installation and the per-call routing context: a repeated or renewed
install, what stays direct, name lookups, and route isolation and restoration.
"""

import asyncio
import importlib
import socket
import sys
import tempfile
from pathlib import Path

import pytest
from tai42_kit.net.url_guard import UrlGuardError, resolve_and_validate

from tai42_toolbox._internal.extensions.proxy_tunnel import RouteConfig
from tai42_toolbox._internal.extensions.socket_routing import (
    current_route,
    install_dispatcher,
    route,
)

from ._proxy_support import (
    _enable_guard,
    _FakeConnectProxy,
    _http_route,
)


@pytest.fixture(autouse=True)
def _dispatcher():
    install_dispatcher()


def test_install_dispatcher_is_idempotent():
    installed = (socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo)
    install_dispatcher()
    assert (socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo) == installed


def test_routing_goes_on_after_the_package_is_imported_again(monkeypatch):
    # A plugin installed on a running server imports the installed ones again, while calls of
    # the earlier import may still be running.
    package = "tai42_toolbox._internal.extensions"
    name = f"{package}.socket_routing"
    earlier = sys.modules[name]
    # Set to what they hold, so that both are put back when the test ends.
    for module in ("socket_routing", "proxy_tunnel"):
        monkeypatch.setattr(sys.modules[package], module, sys.modules[f"{package}.{module}"])
        monkeypatch.delitem(sys.modules, f"{package}.{module}")
    later = importlib.import_module(name)
    assert later is not earlier
    assert later.RouteConfig is not RouteConfig
    later.install_dispatcher()
    try:
        for module in (earlier, later):
            with _FakeConnectProxy() as server:
                cfg = _http_route(connect_address="127.0.0.1", port=server.port)
                with socket.socket() as sock, module.route(cfg):
                    sock.connect(("example.com", 80))
            assert b"CONNECT example.com:80" in server.received
    finally:
        earlier.install_dispatcher()


def test_connection_is_direct_when_no_route_is_active():
    with socket.create_server(("127.0.0.1", 0)) as listener, socket.socket() as sock:
        sock.connect(listener.getsockname())
        conn, peer = listener.accept()
        conn.close()
        assert peer == sock.getsockname()


def test_unix_socket_is_reached_directly_under_a_route():
    # A socket's path has a short limit, which the test's own folder may pass.
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        path = str(Path(folder) / "s")
        with socket.socket(socket.AF_UNIX) as listener, socket.socket(socket.AF_UNIX) as sock, route(_http_route()):
            listener.bind(path)
            listener.listen(1)
            sock.connect(path)
            conn, _ = listener.accept()
            with conn:
                conn.sendall(b"local")
                assert sock.recv(10) == b"local"


def test_lookup_made_to_connect_is_answered_with_the_name():
    with route(_http_route()):
        assert socket.getaddrinfo("site.example", 443, 0, socket.SOCK_STREAM) == [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("site.example", 443))
        ]
        [entry] = socket.getaddrinfo("site.example", 443, socket.AF_INET6, socket.SOCK_STREAM)
        assert entry[4] == ("site.example", 443, 0, 0)


def test_lookup_answers_the_family_of_a_proxys_ipv6_address():
    with route(_http_route(connect_address="2001:db8::1")):
        [entry] = socket.getaddrinfo("site.example", 443, 0, socket.SOCK_STREAM)
    assert entry[0] == socket.AF_INET6


@pytest.mark.parametrize(
    ("cfg", "host", "port", "kind"),
    [
        (_http_route(rdns=False), "localhost", 80, socket.SOCK_STREAM),
        (_http_route(), "127.0.0.1", 80, socket.SOCK_STREAM),
        (_http_route(), "localhost", None, socket.SOCK_STREAM),
        (_http_route(), "localhost", 53, socket.SOCK_DGRAM),
    ],
    ids=["proxy-takes-addresses", "an-address", "no-port", "datagram"],
)
def test_other_lookups_are_made_here(cfg: RouteConfig, host: str, port: int | None, kind: int):
    unrouted = socket.getaddrinfo(host, port, socket.AF_INET, kind)
    with route(cfg):
        assert socket.getaddrinfo(host, port, socket.AF_INET, kind) == unrouted
    assert unrouted[0][4][0] == "127.0.0.1"


def test_url_guard_judges_the_sites_own_address_under_a_route(monkeypatch):
    _enable_guard(monkeypatch)

    async def judge() -> None:
        with route(_http_route()):
            await resolve_and_validate("localhost")

    with pytest.raises(UrlGuardError, match="resolves to non-public address"):
        asyncio.run(judge())


def test_concurrent_calls_each_keep_their_own_route():
    async def connect(cfg: RouteConfig | None, address: tuple[str, int], together: asyncio.Barrier) -> None:
        with route(cfg), socket.socket() as sock:
            await together.wait()
            await asyncio.to_thread(sock.connect, address)

    async def run(port_a: int, port_b: int, direct: tuple[str, int]) -> None:
        together = asyncio.Barrier(3)
        await asyncio.gather(
            connect(_http_route(connect_address="127.0.0.1", port=port_a), ("a.example", 80), together),
            connect(_http_route(connect_address="127.0.0.1", port=port_b), ("b.example", 80), together),
            connect(None, direct, together),
        )

    with _FakeConnectProxy() as a, _FakeConnectProxy() as b, socket.create_server(("127.0.0.1", 0)) as listener:
        asyncio.run(run(a.port, b.port, listener.getsockname()))
        listener.settimeout(5)
        listener.accept()[0].close()
    assert b"CONNECT a.example:80" in a.received
    assert b"CONNECT b.example:80" in b.received


def test_route_resets_on_success_and_on_exception():
    cfg = _http_route()
    with route(cfg):
        assert current_route() is cfg
    assert current_route() is None

    with pytest.raises(RuntimeError, match="boom"), route(cfg):
        raise RuntimeError("boom")
    # The route is reset even when the block raised.
    assert current_route() is None


def test_nested_route_restores_outer_on_inner_exit():
    # Leaving the inner block restores the OUTER route (not None), so nested proxied calls in one task keep routing.
    outer, inner = _http_route(host="outer"), _http_route(host="inner")
    with route(outer):
        with route(inner):
            assert current_route() is inner
        assert current_route() is outer
    assert current_route() is None
