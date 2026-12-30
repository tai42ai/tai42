"""The event loop's own connections for the ``proxy`` tool extension, on asyncio's loop and on uvloop's.

A loop looks names up outside the calling task's context, connects without blocking, and, on
uvloop, opens a connection without Python's socket at all; each of these is given a routed form
that reads the calling task's route. A tunnel is negotiated on a worker thread, so the loop goes on
serving meanwhile.
"""

from __future__ import annotations

import asyncio
import socket
from asyncio.base_events import BaseEventLoop
from asyncio.selector_events import BaseSelectorEventLoop
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from tai42_toolbox._internal.extensions.socket_routing import (
    current_route,
    install_over,
    link_of,
    named_target,
    route_for,
    settle,
    tunnel,
)


def install_loop_dispatcher() -> None:
    """Install the routed loop calls (idempotent); with no active route they change nothing."""
    install_over(BaseEventLoop, "getaddrinfo", _routed_getaddrinfo)
    install_over(BaseSelectorEventLoop, "sock_connect", _routed_sock_connect)
    try:
        import uvloop
    except ImportError:
        # A process without uvloop runs none of its loops.
        return
    install_over(uvloop.Loop, "getaddrinfo", _routed_getaddrinfo)
    install_over(uvloop.Loop, "sock_connect", _routed_sock_connect)
    install_over(uvloop.Loop, "create_connection", _routed_create_connection)


def _routed_getaddrinfo(unrouted: Callable[..., Any]) -> Callable[..., Any]:
    async def getaddrinfo(self, host, port, **options):
        named = named_target(host, port, **options)
        return await unrouted(self, host, port, **options) if named is None else named

    return getaddrinfo


def _routed_sock_connect(unrouted: Callable[..., Any]) -> Callable[..., Any]:
    async def sock_connect(self, sock, address):
        cfg = route_for(sock)
        if cfg is None:
            return await unrouted(self, sock, address)
        timeout = sock.gettimeout()
        opening = asyncio.ensure_future(asyncio.to_thread(tunnel, cfg, link_of(sock), address, timeout))
        try:
            settle(sock, await asyncio.shield(opening), timeout)
        except asyncio.CancelledError:
            opening.add_done_callback(_discard)
            # Ends the shared connection, so the worker thread stops waiting on the proxy.
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()
            raise
        except BaseException:
            sock.close()
            raise
        return None

    return sock_connect


def _discard(opening: asyncio.Future[socket.socket | None]) -> None:
    """Close what a tunnel nobody waits for any more came to."""
    if opening.cancelled() or opening.exception() is not None:
        return
    replacement = opening.result()
    if replacement is not None:
        replacement.close()


def _routed_create_connection(unrouted: Callable[..., Any]) -> Callable[..., Any]:
    async def create_connection(self, protocol_factory, host=None, port=None, **options):
        if current_route() is None or host is None or options.get("sock") is not None:
            return await unrouted(self, protocol_factory, host, port, **options)
        lookup = {name: options.pop(name, 0) for name in ("family", "proto", "flags")}
        sock = await _open_connection(self, host, port, options.pop("local_addr", None), lookup)
        if options.get("ssl") and options.get("server_hostname") is None:
            options["server_hostname"] = host
        try:
            return await unrouted(self, protocol_factory, sock=sock, **options)
        except asyncio.CancelledError:
            # The loop holds the descriptor from before its first wait on, and closes it itself.
            sock.detach()
            raise

    return create_connection


async def _open_connection(loop: asyncio.AbstractEventLoop, host, port, local_addr, lookup) -> socket.socket:
    """Connect to the first of ``host``'s addresses that answers, raising the first one's error when none does."""
    errors: list[OSError] = []
    for family, kind, proto, _, address in await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM, **lookup):
        sock = socket.socket(family, kind, proto)
        try:
            sock.setblocking(False)
            if local_addr is not None:
                sock.bind(local_addr)
            await loop.sock_connect(sock, address)
        except OSError as exc:
            sock.close()
            errors.append(exc)
        except BaseException:
            sock.close()
            raise
        else:
            return sock
    if not errors:
        raise OSError(f"No address found for {host!r}")
    raise errors[0]
