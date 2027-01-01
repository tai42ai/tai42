"""Task-scoped socket routing for the ``proxy`` tool extension.

The active route lives in the kit's :data:`~tai42_kit.clients.connection_scope`, a context variable,
so a proxied call routes only its own connections, concurrent routed/unrouted tasks each carry their
own, and a pooled client of the kit is shared only by calls of one route. :func:`install_dispatcher`
puts a routed form over the stdlib socket's ``connect`` and ``connect_ex`` and over
``socket.getaddrinfo``, once per process; each reads the route as it is called and, with
none, is the call it stands on. A subclass of ``socket.socket``, a TLS socket among them, connects
through the same two methods.

Propagation follows the asyncio task tree (``asyncio.to_thread`` inherits; ``run_in_executor`` and
raw threads do NOT). A connection opened outside the routed window and used again inside it is not
re-routed.
"""

from __future__ import annotations

import functools
import inspect
import os
import socket
import ssl
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from ipaddress import ip_address
from typing import Any, cast

from tai42_kit.clients import connection_scope

from tai42_toolbox._internal.extensions.proxy_tunnel import RouteConfig, open_tunnel

# What ``socket.getaddrinfo`` takes.
_LOOKUP = inspect.signature(socket.getaddrinfo)


def current_route() -> RouteConfig | None:
    """The active route: the connection scope where it is a route, ``None`` under any other."""
    scope = connection_scope.get()
    kind = type(scope)
    # By name: a call already running when the package is imported again holds a route of the earlier class.
    if (kind.__module__, kind.__qualname__) != (RouteConfig.__module__, RouteConfig.__qualname__):
        return None
    return cast("RouteConfig", scope)


@contextmanager
def route(cfg: RouteConfig | None) -> Iterator[RouteConfig | None]:
    """Make ``cfg`` the active route for the duration of the block, ``None`` for no route.

    Every connection opened inside the block (in this task and tasks that inherit its
    context) goes through ``cfg``; the route is reset on exit, on success and on
    exception alike.
    """
    token = connection_scope.set(cfg)
    try:
        yield cfg
    finally:
        connection_scope.reset(token)


def install_over(owner: Any, name: str, make_routed: Callable[[Callable[..., Any]], Callable[..., Any]]) -> None:
    """Put ``make_routed``'s function over ``owner``'s ``name``, handing it the function it stands on.

    Idempotent; a routed function an earlier import of the maker's module left is replaced, not stood on.
    """
    installed = getattr(owner, name)
    if getattr(installed, "make_routed", None) is make_routed:
        return
    unrouted = getattr(installed, "unrouted", installed)
    routed: Any = functools.wraps(unrouted)(make_routed(unrouted))
    routed.make_routed = make_routed
    routed.unrouted = unrouted
    setattr(owner, name, routed)


def install_dispatcher() -> None:
    """Install the routed socket calls (idempotent); with no active route they change nothing."""
    install_over(socket.socket, "connect", _routed_connect)
    install_over(socket.socket, "connect_ex", _routed_connect_ex)
    install_over(socket, "getaddrinfo", _routed_getaddrinfo)


def route_for(sock: socket.socket) -> RouteConfig | None:
    """Return the active route where it applies to ``sock``: a TCP socket, never a Unix or a datagram one."""
    if sock.family not in (socket.AF_INET, socket.AF_INET6) or sock.type != socket.SOCK_STREAM:
        return None
    return current_route()


def link_of(sock: socket.socket) -> socket.socket:
    """Return a second socket on ``sock``'s own connection, which outlives a close of ``sock``."""
    return socket.socket(sock.family, sock.type, sock.proto, fileno=os.dup(sock.fileno()))


def tunnel(cfg: RouteConfig, link: socket.socket, address, timeout: float | None) -> socket.socket | None:
    """Open the tunnel (:func:`open_tunnel`) with no route active: the way to the proxy is itself direct."""
    with route(None):
        return open_tunnel(cfg, link, address, timeout)


def settle(sock: socket.socket, replacement: socket.socket | None, timeout: float | None) -> None:
    """Leave ``sock`` connected to the target: on ``replacement`` where there is one, its own ``timeout`` restored."""
    if replacement is not None:
        with replacement:
            os.dup2(replacement.fileno(), sock.fileno(), inheritable=False)
    sock.settimeout(timeout)


def named_target(host, port, options: Mapping[str, int]) -> list[Any] | None:
    """Answer a lookup made to connect with the name itself, for the proxy to resolve.

    ``None`` leaves the lookup to be made here: no route is active or its proxy takes addresses,
    ``host`` is an address already, or the answer is not one to open a TCP connection with. A lookup
    that names no port is of that last kind: it asks for the host's addresses alone, as a check of
    where a name leads does. ``options`` are the lookup's own, by the names ``socket.getaddrinfo`` gives them.
    """
    cfg = current_route()
    if cfg is None or not cfg.rdns or not host or not port:
        return None
    proto = options.get("proto", 0)
    if options.get("type", 0) not in (0, socket.SOCK_STREAM) or proto not in (0, socket.IPPROTO_TCP):
        return None
    if options.get("flags", 0) & (socket.AI_NUMERICHOST | socket.AI_PASSIVE):
        return None
    name = host.decode("ascii") if isinstance(host, bytes) else host.encode("idna").decode("ascii")
    if _is_address(name):
        return None
    # The socket opened on the answer goes to the proxy, so a proxy's IPv6 address asks for one of that family.
    family = options.get("family", 0) or (socket.AF_INET6 if ":" in cfg.connect_address else socket.AF_INET)
    # The lookup of an address, which asks no server, gives the entry its form and the port its number.
    loopback = "::1" if family == socket.AF_INET6 else "127.0.0.1"
    entries = socket.getaddrinfo(loopback, port, family, socket.SOCK_STREAM, proto)
    return [(*entry[:4], (name, *entry[4][1:])) for entry in entries]


def _is_address(host: str) -> bool:
    try:
        ip_address(host)
    except ValueError:
        return False
    return True


def _routed_getaddrinfo(unrouted: Callable[..., Any]) -> Callable[..., Any]:
    def getaddrinfo(*args, **kwargs):
        options = _LOOKUP.bind(*args, **kwargs).arguments
        named = named_target(options.pop("host"), options.pop("port"), options)
        return unrouted(*args, **kwargs) if named is None else named

    return getaddrinfo


def _routed_connect(unrouted: Callable[..., Any]) -> Callable[..., Any]:
    def connect(self, address):
        cfg = route_for(self)
        if cfg is None:
            return unrouted(self, address)
        timeout = self.gettimeout()
        try:
            settle(self, tunnel(cfg, link_of(self), address, timeout), timeout)
        except BaseException:
            # The connection may stand at the proxy already; it is never left to be used as the target's.
            self.close()
            raise
        return None

    return connect


def _routed_connect_ex(unrouted: Callable[..., Any]) -> Callable[..., Any]:
    def connect_ex(self, address):
        if route_for(self) is None:
            return unrouted(self, address)
        try:
            # Through the class: a subclass's own ``connect`` may be what called this.
            socket.socket.connect(self, address)
        except (ssl.SSLError, socket.gaierror):
            # Their numbers are not the operating system's error codes.
            raise
        except OSError as exc:
            if exc.errno is None:
                raise
            return exc.errno
        return 0

    return connect_ex
