"""Shared rig for the proxy-extension test modules: the tool factory, route and
settings builders, the guard-enable helper, the site and the working proxy real
clients are run against, and the fake proxies that answer wrongly or not at all.
"""

import base64
import contextlib
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Self, override

import pytest
import trustme
from tai42_kit.net import url_guard
from tai42_kit.net.url_guard import UrlGuardSettings

import tai42_toolbox._internal.extensions.proxy_context as proxy_context_module
from tai42_toolbox._internal.extensions.proxy_context import (
    ProxySettings,
)
from tai42_toolbox._internal.extensions.proxy_tunnel import (
    RouteConfig,
)

# For a test whose IPv6 socket is led to a proxy on 127.0.0.1: it connects to that address's IPv4-mapped form.
reaches_the_proxy_over_ipv6 = pytest.mark.allow_hosts(["127.0.0.1", "::1", "::ffff:127.0.0.1"])


def _tool(text: str) -> str:
    return text


def _http_route(
    *,
    host: str = "proxy.example",
    port: int = 8080,
    connect_address: str | None = None,
    is_https: bool = False,
    rdns: bool = True,
    username: str | None = None,
    password: str | None = None,
    connect_timeout: int = 30,
) -> RouteConfig:
    return RouteConfig(
        is_socks=False,
        is_https=is_https,
        proxy_host=host,
        proxy_port=port,
        connect_address=connect_address or host,
        username=username,
        password=password,
        rdns=rdns,
        connect_timeout=connect_timeout,
        socks_type=None,
    )


def _socks_route(
    socks_type: int,
    *,
    host: str = "proxy.example",
    port: int = 1080,
    connect_address: str | None = None,
    rdns: bool = True,
    connect_timeout: int = 30,
) -> RouteConfig:
    return RouteConfig(
        is_socks=True,
        is_https=False,
        proxy_host=host,
        proxy_port=port,
        connect_address=connect_address or host,
        username=None,
        password=None,
        rdns=rdns,
        connect_timeout=connect_timeout,
        socks_type=socks_type,
    )


def _settings(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> ProxySettings:
    settings = ProxySettings(**kwargs)
    monkeypatch.setattr(proxy_context_module, "proxy_settings", lambda: settings)
    return settings


def _enable_guard(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> None:
    settings = UrlGuardSettings(enabled=True, **kwargs)
    monkeypatch.setattr(url_guard, "url_guard_settings", lambda: settings)


class _LoopbackProxy:
    """A one-connection proxy on a loopback port: ``_serve`` handles the connection on a daemon thread
    while the ``with`` block runs, and the block's end waits ``_join_timeout`` seconds for it."""

    _join_timeout: float = 5

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(1)
        self._sock.settimeout(5)
        self.port: int = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        raise NotImplementedError

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._thread.join(timeout=self._join_timeout)
        self._sock.close()


class _FakeConnectProxy(_LoopbackProxy):
    """A loopback HTTP ``CONNECT`` proxy: accepts one connection, records the
    request, and replies with a fixed status line."""

    def __init__(self, response: bytes = b"HTTP/1.1 200 Connection established\r\n\r\n") -> None:
        self.response = response
        self.received = b""
        super().__init__()

    def _serve(self) -> None:
        conn, _ = self._sock.accept()
        with conn:
            conn.settimeout(5)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            self.received = data
            conn.sendall(self.response)


class _ClosingProxy(_LoopbackProxy):
    """Accepts a connection, drains the request, then closes without replying."""

    def _serve(self) -> None:
        conn, _ = self._sock.accept()
        with conn:
            conn.settimeout(5)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk


class _HangingProxy(_LoopbackProxy):
    """Accepts a connection and holds it open without ever answering, so a client
    that set no connect timeout would block forever."""

    def _serve(self) -> None:
        try:
            conn, _ = self._sock.accept()
        except OSError:
            return
        with conn:
            time.sleep(3)


class _TlsConnectProxy(_LoopbackProxy):
    """A loopback HTTPS ``CONNECT`` proxy: TLS-wraps the accepted connection with a
    caller-supplied certificate, reads the CONNECT request over TLS, and replies 200."""

    def __init__(self, server_cert: trustme.LeafCert) -> None:
        self._server_cert = server_cert
        self.received = b""
        super().__init__()

    def _serve(self) -> None:
        conn, _ = self._sock.accept()
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._server_cert.configure_cert(server_ctx)
        try:
            tls_conn = server_ctx.wrap_socket(conn, server_side=True)
        except ssl.SSLError:
            # The client aborted the handshake (it rejected the certificate) — the
            # expected outcome of the hostname-mismatch case; nothing to serve.
            conn.close()
            return
        with tls_conn:
            tls_conn.settimeout(5)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = tls_conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            self.received = data
            tls_conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")


class _TrickleConnectProxy(_LoopbackProxy):
    """Sends its 200 CONNECT reply in small timed chunks, so the client's recv loop
    must iterate several times; every chunk lands within the connect deadline."""

    def __init__(self, chunk_size: int = 4, interval: float = 0.02) -> None:
        self._chunk_size = chunk_size
        self._interval = interval
        super().__init__()

    def _serve(self) -> None:
        conn, _ = self._sock.accept()
        with conn:
            conn.settimeout(5)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            reply = b"HTTP/1.1 200 Connection established\r\n\r\n"
            for i in range(0, len(reply), self._chunk_size):
                try:
                    conn.sendall(reply[i : i + self._chunk_size])
                except OSError:
                    return
                time.sleep(self._interval)


class _SlowHeaderProxy(_LoopbackProxy):
    """Dribbles partial header bytes slowly, never sending the terminator, then holds the
    connection open — each byte faster than one connect timeout, so only the whole-negotiation
    deadline bounds the wait."""

    def __init__(self, interval: float, count: int) -> None:
        self._interval = interval
        self._count = count
        super().__init__()

    def _serve(self) -> None:
        conn, _ = self._sock.accept()
        with conn:
            conn.settimeout(5)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            for _ in range(self._count):
                try:
                    conn.sendall(b"X")
                except OSError:
                    return
                time.sleep(self._interval)
            time.sleep(3)

    _join_timeout = 8


class _OversizedHeaderProxy(_LoopbackProxy):
    """Replies with header bytes that never terminate and overflow the header cap."""

    def __init__(self, size: int) -> None:
        self._size = size
        super().__init__()

    def _serve(self) -> None:
        conn, _ = self._sock.accept()
        with conn:
            conn.settimeout(5)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            try:
                conn.sendall(b"HTTP/1.1 200 OK\r\n" + b"X" * self._size)
            except OSError:
                return
            time.sleep(1)


class _HangingTlsHandshakeProxy(_LoopbackProxy):
    """Accepts the TCP connection for an HTTPS proxy but never runs the TLS handshake, then holds
    the socket open, so only the connect deadline can bound the client's ``wrap_socket`` wait."""

    def _serve(self) -> None:
        try:
            conn, _ = self._sock.accept()
        except OSError:
            return
        with conn:
            time.sleep(4)

    _join_timeout = 6


class _Hello(BaseHTTPRequestHandler):
    # The connection stays open after an answer: uvloop drops what a TLS stream still holds when it ends.
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        body = b"hello from the site" * 20_000
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @override
    def log_message(self, format: str, *args: object) -> None:
        """Keep the test output quiet."""


class _RecordingServer(ThreadingHTTPServer):
    """Keeps the address each connection it accepts comes from, in order."""

    def __init__(self) -> None:
        self.connections: list[tuple[str, int]] = []
        super().__init__(("127.0.0.1", 0), _Hello)

    def process_request(self, request, client_address) -> None:
        self.connections.append(client_address)
        super().process_request(request, client_address)


class _Site:
    """A web site on a loopback port, over TLS where a certificate is given.

    ``connections`` keeps the address each of its connections comes from.
    """

    def __init__(self, cert: trustme.LeafCert | None = None) -> None:
        self._server = _RecordingServer()
        self.connections = self._server.connections
        if cert is not None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            cert.configure_cert(context)
            self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
        self.port: int = self._server.server_address[1]

    def __enter__(self) -> Self:
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()


class _TunnelProxy:
    """A working proxy of the kind ``scheme`` names, on a loopback port.

    Every tunnel leads to ``site_port``, whatever target is asked for; ``targets`` and
    ``sign_ins`` keep what each client sent, ``exits`` the address each tunnel reaches the site from.
    """

    def __init__(self, scheme: str, site_port: int, cert: trustme.LeafCert | None = None) -> None:
        self._scheme = scheme
        self._site_port = site_port
        self._cert = cert
        self.targets: list[tuple[str, int]] = []
        self.sign_ins: list[str | None] = []
        self.exits: list[tuple[str, int]] = []
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._listener.getsockname()[1]

    def url(self, userinfo: str = "") -> str:
        return f"{self._scheme}://{userinfo}127.0.0.1:{self.port}"

    def __enter__(self) -> Self:
        threading.Thread(target=self._accept, daemon=True).start()
        return self

    def __exit__(self, *args: object) -> None:
        # A close alone does not end an accept another thread is in.
        with contextlib.suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()

    def _accept(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                conn, _ = self._listener.accept()
                threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        if self._cert is not None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self._cert.configure_cert(context)
            conn = context.wrap_socket(conn, server_side=True)
        with conn, contextlib.suppress(OSError):
            conn.settimeout(10)
            {"http": self._http, "https": self._http}.get(self._scheme, self._socks)(conn)
            self._relay(conn)

    def _http(self, conn: socket.socket) -> None:
        request = b""
        while not request.endswith(b"\r\n\r\n"):
            request += _exactly(conn, 1)
        lines = request.decode().split("\r\n")
        host, _, port = lines[0].split()[1].rpartition(":")
        self.targets.append((host, int(port)))
        signed = [line.split()[-1] for line in lines if line.startswith("Proxy-Authorization: Basic ")]
        self.sign_ins.append(base64.b64decode(signed[0]).decode() if signed else None)
        conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")

    def _socks(self, conn: socket.socket) -> None:
        if _exactly(conn, 1) == b"\x04":
            self._socks4(conn)
        else:
            self._socks5(conn)

    def _socks4(self, conn: socket.socket) -> None:
        _, port, address = _exactly(conn, 1), int.from_bytes(_exactly(conn, 2)), _exactly(conn, 4)
        self.sign_ins.append(_until_zero(conn) or None)
        named = address[:3] == bytes(3)
        self.targets.append((_until_zero(conn) if named else socket.inet_ntoa(address), port))
        conn.sendall(b"\x00\x5a" + bytes(6))

    def _socks5(self, conn: socket.socket) -> None:
        methods = _exactly(conn, _exactly(conn, 1)[0])
        if 2 in methods:
            conn.sendall(b"\x05\x02")
            _exactly(conn, 1)
            user = _exactly(conn, _exactly(conn, 1)[0]).decode()
            password = _exactly(conn, _exactly(conn, 1)[0]).decode()
            self.sign_ins.append(f"{user}:{password}")
            conn.sendall(b"\x01\x00")
        else:
            self.sign_ins.append(None)
            conn.sendall(b"\x05\x00")
        kind = _exactly(conn, 4)[3]
        if kind == 3:
            host = _exactly(conn, _exactly(conn, 1)[0]).decode()
        elif kind == 1:
            host = socket.inet_ntoa(_exactly(conn, 4))
        else:
            host = socket.inet_ntop(socket.AF_INET6, _exactly(conn, 16))
        self.targets.append((host, int.from_bytes(_exactly(conn, 2))))
        conn.sendall(b"\x05\x00\x00\x01" + bytes(6))

    def _relay(self, conn: socket.socket) -> None:
        with socket.create_connection(("127.0.0.1", self._site_port)) as site:
            self.exits.append(site.getsockname())
            site.setblocking(False)
            conn.setblocking(False)
            while True:
                moved = [_pass_on(conn, site), _pass_on(site, conn)]
                if None in moved:
                    return
                if not any(moved):
                    time.sleep(0.001)


def _pass_on(source: socket.socket, sink: socket.socket) -> bool | None:
    """Move what ``source`` holds to ``sink``: whether there was any, ``None`` at its end."""
    try:
        data = source.recv(65536)
    except (BlockingIOError, ssl.SSLWantReadError):
        return False
    if not data:
        return None
    sink.settimeout(10)
    sink.sendall(data)
    sink.setblocking(False)
    return True


def _exactly(conn: socket.socket, count: int) -> bytes:
    data = b""
    while len(data) < count:
        chunk = conn.recv(count - len(data))
        if not chunk:
            raise ConnectionError("The client closed the connection")
        data += chunk
    return data


def _until_zero(conn: socket.socket) -> str:
    text = b""
    while not text.endswith(b"\x00"):
        text += _exactly(conn, 1)
    return text[:-1].decode()
