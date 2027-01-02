"""Socket routing: the way of one connection through an HTTP/HTTPS/SOCKS proxy, route
building, proxy selection over the pool, and the proxy settings/env reading.
"""

import asyncio
import base64
import logging
import socket
import ssl
import time
import traceback

import pytest
import trustme
from pydantic import ValidationError
from tai42_kit.net import url_guard
from tai42_kit.net.url_guard import UrlGuardError

import tai42_toolbox._internal.extensions.proxy_context as proxy_context_module
from tai42_toolbox._internal.extensions.proxy_context import (
    ProxySettings,
    _select_proxy_url,
    build_route,
)
from tai42_toolbox._internal.extensions.proxy_tunnel import RouteConfig
from tai42_toolbox._internal.extensions.socket_routing import (
    install_dispatcher,
    route,
)

from ._proxy_support import (
    _ClosingProxy,
    _enable_guard,
    _FakeConnectProxy,
    _HangingProxy,
    _HangingTlsHandshakeProxy,
    _http_route,
    _OversizedHeaderProxy,
    _settings,
    _SlowHeaderProxy,
    _socks_route,
    _TlsConnectProxy,
    _TrickleConnectProxy,
    reaches_the_proxy_over_ipv6,
)


@pytest.fixture(autouse=True)
def _dispatcher():
    install_dispatcher()


def _connect(cfg: RouteConfig, address: tuple = ("example.com", 80), timeout: float | None = None) -> None:
    """Connect one socket through ``cfg`` and close it."""
    with socket.socket() as sock, route(cfg):
        sock.settimeout(timeout)
        sock.connect(address)


@pytest.fixture
def trusted_ca(tmp_path, monkeypatch) -> trustme.CA:
    """A certificate authority the process trusts for the test."""
    ca = trustme.CA()
    ca_file = tmp_path / "trustme-ca.pem"
    ca_file.write_bytes(ca.cert_pem.bytes())
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
    monkeypatch.setenv("SSL_CERT_DIR", "")
    return ca


def test_http_connect_tunnels_and_restores_caller_timeout():
    with _FakeConnectProxy() as server:
        cfg = _http_route(host="the-proxy", connect_address="127.0.0.1", port=server.port)
        with socket.socket() as sock, route(cfg):
            sock.settimeout(12)
            sock.connect(("example.com", 80))
            # The caller's timeout is restored after the negotiation window.
            assert sock.gettimeout() == 12
    assert b"CONNECT example.com:80 HTTP/1.1" in server.received
    assert b"Proxy-Authorization" not in server.received


@pytest.mark.parametrize(("password", "sent"), [("pass", b"user:pass"), ("", b"user:"), (None, b"user:")])
def test_http_connect_signs_in_whenever_there_is_a_user_name(password: str | None, sent: bytes):
    with _FakeConnectProxy() as server:
        _connect(_http_route(connect_address="127.0.0.1", port=server.port, username="user", password=password))
    assert f"Proxy-Authorization: Basic {base64.b64encode(sent).decode()}\r\n".encode() in server.received


@reaches_the_proxy_over_ipv6
def test_http_connect_brackets_an_ipv6_target():
    with _FakeConnectProxy() as server:
        cfg = _http_route(connect_address="127.0.0.1", port=server.port)
        with socket.socket(socket.AF_INET6) as sock, route(cfg):
            sock.connect(("2001:db8::7", 443, 0, 0))
    assert server.received.startswith(b"CONNECT [2001:db8::7]:443 HTTP/1.1\r\nHost: [2001:db8::7]:443\r\n")


def test_first_bytes_of_the_target_arriving_with_the_proxys_answer_are_kept():
    greeting = b"220 mail.example ready\r\n"
    with (
        _FakeConnectProxy(response=b"HTTP/1.1 200 OK\r\n\r\n" + greeting) as server,
        socket.socket() as sock,
        route(_http_route(connect_address="127.0.0.1", port=server.port)),
    ):
        sock.settimeout(5)
        sock.connect(("mail.example", 25))
        assert sock.recv(4096) == greeting


def test_connect_ex_goes_through_the_proxy():
    with (
        _FakeConnectProxy() as server,
        socket.socket() as sock,
        route(_http_route(connect_address="127.0.0.1", port=server.port)),
    ):
        assert sock.connect_ex(("example.com", 53)) == 0
    assert b"CONNECT example.com:53 HTTP/1.1" in server.received


def test_connect_ex_answers_the_error_number_of_a_proxy_that_refuses_the_connection():
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
    with socket.socket() as sock, route(_http_route(connect_address="127.0.0.1", port=port)):
        assert sock.connect_ex(("example.com", 53)) != 0


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (b"HTTP/1.1 403 Forbidden\r\n\r\n", "Proxy rejected"),
        (b"HTTP/1.1\r\n\r\n", "Malformed proxy CONNECT response"),
        (b"HTTP/1.1 OK banana\r\n\r\n", "Malformed proxy CONNECT response"),
        (b"\r\n\r\n", "Malformed proxy CONNECT response"),
    ],
)
def test_http_connect_raises_and_closes_the_socket_on_an_answer_that_opens_no_tunnel(response: bytes, message: str):
    with (
        _FakeConnectProxy(response=response) as server,
        socket.socket() as sock,
        route(_http_route(connect_address="127.0.0.1", port=server.port)),
    ):
        with pytest.raises(OSError, match=message):
            sock.connect(("example.com", 80))
        assert sock.fileno() == -1


def test_http_connect_raises_when_proxy_closes_without_response():
    with _ClosingProxy() as server, pytest.raises(OSError, match="Connection closed by proxy"):
        _connect(_http_route(connect_address="127.0.0.1", port=server.port))


def test_http_connect_succeeds_when_reply_arrives_in_multiple_chunks():
    with _TrickleConnectProxy(chunk_size=4, interval=0.02) as server:
        _connect(_http_route(connect_address="127.0.0.1", port=server.port, connect_timeout=5))


def test_http_connect_deadline_bounds_a_slow_trickle_proxy():
    # A proxy dribbling header bytes forever would reset a per-recv timeout indefinitely; the
    # whole-negotiation deadline bounds the wait to ~connect_timeout instead.
    with _SlowHeaderProxy(interval=0.7, count=10) as server:
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            _connect(_http_route(connect_address="127.0.0.1", port=server.port, connect_timeout=1))
        assert time.monotonic() - start < 2


def test_http_connect_rejects_oversized_response_headers():
    with _OversizedHeaderProxy(size=70 * 1024) as server, pytest.raises(OSError, match="headers exceeded"):
        _connect(_http_route(connect_address="127.0.0.1", port=server.port, connect_timeout=5))


def test_http_connect_times_out_on_a_hanging_proxy():
    with _HangingProxy() as server, pytest.raises(TimeoutError):
        _connect(_http_route(connect_address="127.0.0.1", port=server.port, connect_timeout=1))


def test_https_proxy_connects_to_validated_ip_but_verifies_original_hostname(trusted_ca):
    # The TCP connection targets the validated IP while TLS SNI and cert verification use the
    # original hostname; the handshake succeeds only because they use proxy_host, not the IP.
    hostname = "proxy.internal.example"
    with _TlsConnectProxy(trusted_ca.issue_cert(hostname)) as server:
        cfg = _http_route(host=hostname, connect_address="127.0.0.1", port=server.port, is_https=True)
        _connect(cfg, ("example.com", 443))
    assert b"CONNECT example.com:443 HTTP/1.1" in server.received


def test_https_proxy_verification_fails_when_hostname_does_not_match(trusted_ca):
    with _TlsConnectProxy(trusted_ca.issue_cert("someone-else.example")) as server:
        cfg = _http_route(host="proxy.internal.example", connect_address="127.0.0.1", port=server.port, is_https=True)
        with pytest.raises(ssl.SSLCertVerificationError):
            _connect(cfg, ("example.com", 443))


def test_https_proxy_socket_takes_the_calls_an_ordinary_one_does(trusted_ca, caplog):
    caplog.set_level(logging.WARNING)
    with _TlsConnectProxy(trusted_ca.issue_cert("proxy.example")) as server:
        cfg = _http_route(connect_address="127.0.0.1", port=server.port, is_https=True)
        with socket.socket() as sock, route(cfg):
            sock.settimeout(5)
            sock.connect(("example.com", 443))
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(4)
            assert sock.gettimeout() == 4
            # The proxy hangs up after its answer, which the socket sees as the end of the stream.
            assert sock.recv(10) == b""
    assert not caplog.records


def test_https_proxy_connect_bounds_a_hanging_tls_handshake():
    # The TLS handshake runs under the same whole-negotiation deadline as the connect; a proxy
    # that never runs the handshake would block ``wrap_socket`` forever without it.
    with _HangingTlsHandshakeProxy() as server:
        cfg = _http_route(connect_address="127.0.0.1", port=server.port, is_https=True, connect_timeout=1)
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            _connect(cfg, ("example.com", 443))
        assert time.monotonic() - start < 2


def test_socks_connect_times_out_on_a_hanging_proxy():
    import socks

    with _HangingProxy() as server:
        cfg = _socks_route(socks.SOCKS5, connect_address="127.0.0.1", port=server.port, connect_timeout=1)
        # PySocks wraps the expiry as a ProxyError (an OSError subclass).
        with pytest.raises(socks.ProxyError):
            _connect(cfg)


@pytest.mark.parametrize(("own", "during"), [(None, 7), (5, 5)])
def test_socks_negotiates_under_the_callers_timeout_or_the_routes_and_restores_it(monkeypatch, own, during):
    import socks

    seen: list[float | None] = []
    monkeypatch.setattr(socks.socksocket, "connect", lambda self, target: seen.append(self.gettimeout()))

    cfg = _socks_route(socks.SOCKS5, connect_address="127.0.0.1", connect_timeout=7)
    with socket.socket() as sock, route(cfg):
        sock.settimeout(own)
        sock.connect(("example.com", 80))
        assert seen == [during]
        assert sock.gettimeout() == own


@pytest.mark.parametrize("scheme", ["http", "https", "socks4", "socks4a", "socks5", "socks5h"])
def test_build_route_hands_on_the_user_name_and_password_the_address_stands_for(monkeypatch, scheme):
    _settings(monkeypatch, pool=[f"{scheme}://us%40er:p%40ss%3A%2F@proxy.example:1080"])
    cfg = asyncio.run(build_route(None))
    assert (cfg.username, cfg.password) == ("us@er", "p@ss:/")


def test_build_route_rotates_over_the_operator_pool_when_omitted(monkeypatch):
    _settings(monkeypatch, pool=["http://pool-proxy.example:8080"])
    cfg = asyncio.run(build_route(None))
    assert cfg.proxy_host == "pool-proxy.example"
    assert cfg.proxy_port == 8080
    assert cfg.is_socks is False


def test_build_route_accepts_a_pool_selection(monkeypatch):
    _settings(monkeypatch, pool=["http://a.example:8080", "http://b.example:8080"])
    cfg = asyncio.run(build_route(["http://a.example:8080"]))
    assert cfg.proxy_host == "a.example"


def test_build_route_rejects_an_out_of_pool_url_by_default(monkeypatch):
    _settings(monkeypatch, pool=["http://trusted.example:8080"])
    with pytest.raises(ValueError, match="not in the operator pool"):
        asyncio.run(build_route(["http://attacker.example:8080"]))


def test_build_route_accepts_a_caller_url_when_allowed(monkeypatch):
    _settings(monkeypatch, pool=[], allow_caller_urls=True)
    cfg = asyncio.run(build_route(["http://caller.example:8080"]))
    assert cfg.proxy_host == "caller.example"


def test_build_route_raises_when_no_proxies_available(monkeypatch):
    _settings(monkeypatch, pool=[])
    with pytest.raises(ValueError, match="No proxies available"):
        asyncio.run(build_route(None))


def test_build_route_parses_a_socks4_url(monkeypatch):
    import socks

    _settings(monkeypatch, pool=["socks4a://proxy.example:1080"])
    cfg = asyncio.run(build_route(None))
    assert cfg.is_socks is True
    assert cfg.socks_type == socks.SOCKS4
    assert cfg.rdns is True


def test_build_route_rejects_a_hostless_proxy_url(monkeypatch):
    _settings(monkeypatch, pool=[], allow_caller_urls=True)
    with pytest.raises(ValueError, match="has no host"):
        asyncio.run(build_route(["http://:8080"]))


def test_build_route_rejects_an_unsupported_scheme(monkeypatch):
    _settings(monkeypatch, pool=[], allow_caller_urls=True)
    with pytest.raises(ValueError, match="Unsupported proxy scheme"):
        asyncio.run(build_route(["ftp://host.example:21"]))


def test_build_route_rejects_an_out_of_range_port(monkeypatch):
    _settings(monkeypatch, pool=[], allow_caller_urls=True)
    with pytest.raises(ValueError, match="out-of-range port") as excinfo:
        asyncio.run(build_route(["http://host.example:99999"]))
    # The domain-specific error names the offending proxy, not a bare stdlib message.
    assert "host.example" in str(excinfo.value)


@pytest.mark.parametrize("password", ["se#cret", "se/cret", "se?cret"])
def test_build_route_port_error_shows_no_part_of_an_unescaped_password(monkeypatch, password: str):
    _settings(monkeypatch, pool=[f"http://user:{password}@h.example:8080"])
    with pytest.raises(ValueError, match="out-of-range port") as excinfo:
        asyncio.run(build_route(None))
    assert str(excinfo.value) == "Proxy URL has an out-of-range port: 'http://***@h.example:8080'"
    # The parser's own text quotes the password's start.
    assert "'se'" not in "".join(traceback.format_exception(excinfo.value))


@pytest.mark.parametrize("sign", ["#", "/", "?"])
@pytest.mark.parametrize("user", ["user", ""])
@pytest.mark.parametrize("port", [":8080", ""])
def test_a_refused_proxy_url_shows_no_password_that_starts_unescaped(monkeypatch, sign: str, user: str, port: str):
    _settings(monkeypatch, pool=["http://trusted.example:8080"])
    with pytest.raises(ValueError, match="not in the operator pool") as excinfo:
        asyncio.run(build_route([f"http://{user}:{sign}cret@h.example{port}"]))
    assert str(excinfo.value).startswith(f"Proxy URL 'http://***@h.example{port}' is not in the operator pool")


@pytest.mark.parametrize("sign", ["#", "/", "?"])
@pytest.mark.parametrize("port", [":8080", ""])
def test_a_hostless_proxy_url_shows_no_password_that_starts_unescaped(monkeypatch, sign: str, port: str):
    _settings(monkeypatch, pool=[f"http://:{sign}cret@h.example{port}"])
    with pytest.raises(ValueError, match="has no host") as excinfo:
        asyncio.run(build_route(None))
    assert str(excinfo.value) == f"Proxy URL has no host: 'http://***@h.example{port}'"


def test_build_route_out_of_pool_error_redacts_userinfo(monkeypatch):
    _settings(monkeypatch, pool=["http://trusted.example:8080"])
    with pytest.raises(ValueError, match="not in the operator pool") as excinfo:
        asyncio.run(build_route(["http://alice:s3cr3t-pw@attacker.example:8080"]))
    message = str(excinfo.value)
    assert "s3cr3t-pw" not in message
    assert "***@attacker.example:8080" in message


def test_build_route_hostless_error_redacts_userinfo(monkeypatch):
    _settings(monkeypatch, pool=[], allow_caller_urls=True)
    with pytest.raises(ValueError, match="has no host") as excinfo:
        asyncio.run(build_route(["http://alice:s3cr3t-pw@:8080"]))
    assert "s3cr3t-pw" not in str(excinfo.value)


def test_build_route_socks_missing_extra_raises_install_hint(monkeypatch):
    import sys

    _settings(monkeypatch, pool=["socks5://proxy.example:1080"])
    monkeypatch.setitem(sys.modules, "socks", None)
    with pytest.raises(ImportError, match=r"tai42-toolbox\[proxy\]"):
        asyncio.run(build_route(None))


def test_select_proxy_url_treats_empty_list_as_pool_rotation(monkeypatch):
    settings = ProxySettings(pool=["http://pool.example:8080"])
    assert _select_proxy_url([], settings) == "http://pool.example:8080"


def test_select_proxy_url_rotates_over_the_full_candidate_pool(monkeypatch):
    # Selection hands secrets.choice the whole candidate list so rotation can reach any entry.
    pool = ["http://a.example:8080", "http://b.example:8080", "http://c.example:8080"]
    settings = ProxySettings(pool=pool)
    seen: dict[str, object] = {}

    def fake_choice(candidates):
        seen["candidates"] = list(candidates)
        return candidates[-1]

    monkeypatch.setattr(proxy_context_module.secrets, "choice", fake_choice)

    chosen = _select_proxy_url(None, settings)
    assert seen["candidates"] == pool
    assert chosen == "http://c.example:8080"


def test_operator_pool_host_is_not_guarded(monkeypatch):
    # A private-IP pool entry (a corporate egress proxy) still routes with the guard
    # ON: the pool is trusted-by-configuration and resolve_and_validate is never called.
    _settings(monkeypatch, pool=["http://10.0.0.1:8080"])
    _enable_guard(monkeypatch)

    async def fail_if_called(host: str) -> str:
        raise AssertionError("operator pool host must not be validated")

    monkeypatch.setattr(url_guard, "resolve_and_validate", fail_if_called)

    cfg = asyncio.run(build_route(None))
    assert cfg.connect_address == "10.0.0.1"
    assert cfg.proxy_host == "10.0.0.1"


def test_caller_http_proxy_host_is_validated_and_connects_to_validated_ip(monkeypatch):
    _settings(monkeypatch, pool=[], allow_caller_urls=True)
    _enable_guard(monkeypatch)

    async def resolve(host: str) -> str:
        assert host == "caller-proxy.example"
        return "203.0.113.9"

    monkeypatch.setattr(url_guard, "resolve_and_validate", resolve)

    cfg = asyncio.run(build_route(["https://caller-proxy.example:8443"]))
    # The validated IP is the connect target; the hostname stays for TLS SNI/verify.
    assert cfg.connect_address == "203.0.113.9"
    assert cfg.proxy_host == "caller-proxy.example"
    assert cfg.is_https is True


def test_caller_socks_proxy_host_receives_the_validated_address(monkeypatch):
    _settings(monkeypatch, pool=[], allow_caller_urls=True)
    _enable_guard(monkeypatch)

    async def resolve(host: str) -> str:
        return "203.0.113.9"

    monkeypatch.setattr(url_guard, "resolve_and_validate", resolve)

    cfg = asyncio.run(build_route(["socks5h://caller-proxy.example:1080"]))
    assert cfg.connect_address == "203.0.113.9"
    assert cfg.proxy_host == "caller-proxy.example"
    assert cfg.is_socks is True


def test_caller_http_proxy_to_internal_address_is_rejected(monkeypatch):
    _settings(monkeypatch, pool=[], allow_caller_urls=True)
    _enable_guard(monkeypatch)
    with pytest.raises(UrlGuardError):
        asyncio.run(build_route(["http://127.0.0.1:8080"]))


def test_caller_socks_proxy_to_internal_address_is_rejected(monkeypatch):
    _settings(monkeypatch, pool=[], allow_caller_urls=True)
    _enable_guard(monkeypatch)
    with pytest.raises(UrlGuardError):
        asyncio.run(build_route(["socks5://127.0.0.1:1080"]))


def test_caller_proxy_not_guarded_when_guard_disabled(monkeypatch):
    # The root conftest disables the guard by default. A caller URL at loopback then
    # parses without validation (the operator opt-out is the existing behavior).
    _settings(monkeypatch, pool=[], allow_caller_urls=True)
    cfg = asyncio.run(build_route(["http://127.0.0.1:8080"]))
    assert cfg.connect_address == "127.0.0.1"


def test_proxy_settings_returns_a_proxy_settings_instance():
    from tai42_toolbox._internal.extensions.proxy_context import proxy_settings

    assert isinstance(proxy_settings(), ProxySettings)


def test_pool_reads_the_prefixed_env(monkeypatch):
    monkeypatch.setenv("PROXY_POOL", '["http://from-env.example:8080"]')
    assert ProxySettings().pool == ["http://from-env.example:8080"]


def test_bare_unprefixed_proxies_env_is_ignored(monkeypatch):
    # An unprefixed PROXIES env is not read; the pool reads only the PROXY_-prefixed
    # PROXY_POOL, so an ambient PROXIES value leaves the pool empty.
    monkeypatch.setenv("PROXIES", '["http://ambient.example:9999"]')
    assert ProxySettings().pool == []


def test_connect_timeout_and_allow_caller_urls_read_prefixed_env(monkeypatch):
    monkeypatch.setenv("PROXY_CONNECT_TIMEOUT", "7")
    monkeypatch.setenv("PROXY_ALLOW_CALLER_URLS", "true")
    settings = ProxySettings()
    assert settings.connect_timeout == 7
    assert settings.allow_caller_urls is True


@pytest.mark.parametrize("value", ["0", "-1"])
def test_connect_timeout_rejects_non_positive_values(monkeypatch, value):
    # A non-positive timeout would silently break every proxied connect; it must fail at construction.
    monkeypatch.setenv("PROXY_CONNECT_TIMEOUT", value)
    with pytest.raises(ValidationError):
        ProxySettings()
