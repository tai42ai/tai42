"""The way one TCP connection takes to its target through a proxy.

An ``http``/``https`` proxy is asked with a stdlib-only ``CONNECT``; a ``socks`` one through
PySocks, imported on the first such connection only, per the ``proxy`` extra.
"""

from __future__ import annotations

import base64
import socket
import ssl
import time
from dataclasses import dataclass

from tai42_toolbox._internal.extensions.tls_bridge import bridge

# Cap on buffered CONNECT response headers; a proxy that never terminates them is refused, not buffered unbounded.
_MAX_PROXY_HEADER_BYTES = 64 * 1024


@dataclass(frozen=True)
class RouteConfig:
    """One parsed proxy route: where to connect and how to negotiate.

    ``connect_address`` is what the socket connects to (an SSRF-validated IP for a
    caller-supplied proxy, else the proxy hostname); ``proxy_host`` keeps the hostname for
    an HTTPS proxy's TLS SNI and certificate verification. ``rdns`` says whether the proxy
    is given the target's name to resolve.
    """

    is_socks: bool
    is_https: bool
    proxy_host: str
    proxy_port: int
    connect_address: str
    username: str | None
    password: str | None
    rdns: bool
    connect_timeout: int
    # PySocks proxy-type constant for a SOCKS route; ``None`` for the HTTP/HTTPS path.
    socks_type: int | None


def load_socks():
    """Import PySocks, surfacing the ``proxy`` extra hint when it is absent."""
    try:
        import socks
    except ImportError as exc:
        raise ImportError(
            "SOCKS proxy support needs the PySocks library. Install it with: pip install 'tai42-toolbox[proxy]'"
        ) from exc
    return socks


def open_tunnel(route: RouteConfig, link: socket.socket, address, timeout: float | None) -> socket.socket | None:
    """Connect ``link`` to ``address`` through the proxy, blocking until the tunnel stands or fails.

    ``link`` shares its connection with the caller's socket and is closed here. The answer is
    ``None`` when that connection is the tunnel itself, and otherwise, for an HTTPS proxy, the
    socket the caller's has to be replaced with. ``timeout`` is the caller's own, which a SOCKS
    negotiation keeps to when it is set.
    """
    host, port = address[:2]
    with link:
        # A mapped answer lets an IPv6 socket reach a proxy that has an IPv4 address alone.
        proxy_address = socket.getaddrinfo(
            route.connect_address, route.proxy_port, link.family, socket.SOCK_STREAM, flags=socket.AI_V4MAPPED
        )[0][4]
        if route.is_socks:
            _connect_through_socks(route, link, proxy_address, (host, port), timeout or route.connect_timeout)
            return None
        return _connect_through_http(route, link, proxy_address, host, port)


def _connect_through_socks(route: RouteConfig, link: socket.socket, proxy_address, target, timeout: float) -> None:
    socks = load_socks()
    with socks.socksocket(link.family, link.type, link.proto, fileno=link.detach()) as proxied:
        proxied.set_proxy(
            route.socks_type,
            proxy_address[0],
            proxy_address[1],
            rdns=route.rdns,
            username=route.username,
            password=route.password,
        )
        proxied.settimeout(timeout)
        proxied.connect(target)


def _connect_through_http(
    route: RouteConfig, link: socket.socket, proxy_address, host: str, port: int
) -> socket.socket | None:
    """Tunnel with a ``CONNECT``, the whole negotiation under one ``route.connect_timeout`` deadline."""
    deadline = time.monotonic() + route.connect_timeout
    request = _build_connect_request(host, port, route)
    link.settimeout(_time_left(deadline))
    link.connect(proxy_address)
    if not route.is_https:
        _request_tunnel(link, request, deadline)
        return None
    link.settimeout(_time_left(deadline))
    # Verify the proxy cert using the original hostname (SNI), not the validated IP.
    secured = ssl.create_default_context().wrap_socket(link, server_hostname=route.proxy_host)
    try:
        _request_tunnel(secured, request, deadline)
        return bridge(secured)
    except BaseException:
        secured.close()
        raise


def _time_left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("The proxy did not open the tunnel in time")
    return left


def _build_connect_request(host: str, port: int, route: RouteConfig) -> bytes:
    """The encoded ``CONNECT`` request line + headers.

    Adds Basic proxy auth when the route carries a user name, its password empty when none is given.
    """
    authority = f"[{host}]:{port}" if ":" in host else f"{host.encode('idna').decode()}:{port}"
    request = f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n"
    if route.username:
        credentials = base64.b64encode(f"{route.username}:{route.password or ''}".encode()).decode()
        request += f"Proxy-Authorization: Basic {credentials}\r\n"
    return f"{request}\r\n".encode()


def _request_tunnel(sock: socket.socket, request: bytes, deadline: float) -> None:
    sock.settimeout(_time_left(deadline))
    sock.sendall(request)
    _check_connect_status(_read_connect_response(sock, deadline))


def _read_connect_response(sock: socket.socket, deadline: float) -> bytes:
    """Read the proxy's ``CONNECT`` response up to the header terminator and not one byte further.

    What follows the terminator is the target's and stays unread. Each recv is bounded by the
    time left to ``deadline`` and the buffer capped at ``_MAX_PROXY_HEADER_BYTES``.
    """
    response = bytearray()
    while not response.endswith(b"\r\n\r\n"):
        if len(response) >= _MAX_PROXY_HEADER_BYTES:
            raise OSError(f"Proxy response headers exceeded {_MAX_PROXY_HEADER_BYTES} bytes")
        sock.settimeout(_time_left(deadline))
        data = sock.recv(1)
        if not data:
            raise OSError("Connection closed by proxy")
        response += data
    return bytes(response)


def _check_connect_status(response: bytes) -> None:
    """Raise ``OSError`` unless the proxy's ``CONNECT`` response status line is a well-formed ``200``."""
    status = response.split(b"\r\n")[0]
    parts = status.split()
    if len(parts) < 2:
        raise OSError(f"Malformed proxy CONNECT response: {status!r}")
    try:
        code = int(parts[1])
    except ValueError as exc:
        raise OSError(f"Malformed proxy CONNECT response: {status!r}") from exc
    if code != 200:
        raise OSError(f"Proxy rejected connection: {status!r}")
