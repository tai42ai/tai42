"""A TLS connection offered as an ordinary TCP socket.

Clients act on a connection's descriptor: they set options on it, wrap it in a TLS session of
their own, or hand it to an event loop. A TLS session has no such descriptor, so its bytes are
carried over a loopback connection whose near end is one.
"""

from __future__ import annotations

import logging
import selectors
import socket
import ssl
import struct
import threading

logger = logging.getLogger(__name__)

_CHUNK_BYTES = 64 * 1024


def bridge(secured: ssl.SSLSocket) -> socket.socket:
    """Return a socket whose bytes are carried over ``secured``, which the bridge owns from here on.

    One daemon thread carries both directions until either side ends. TLS carries no half-close:
    once the near end stops sending, both directions end.
    """
    near, far = _loopback_pair()
    # The client sets its own options on the near end alone; a request it sends in parts must not wait here.
    for end in (near, far, secured):
        end.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    threading.Thread(target=_carry, args=(secured, far), name="proxy-tls-bridge", daemon=True).start()
    return near


def _loopback_pair() -> tuple[socket.socket, socket.socket]:
    with socket.create_server(("127.0.0.1", 0), backlog=1) as listener:
        near = socket.create_connection(listener.getsockname())
        far, peer = listener.accept()
    if peer != near.getsockname():
        near.close()
        far.close()
        raise ConnectionError("Another process connected to the proxy tunnel's loopback port")
    return near, far


def _carry(secured: ssl.SSLSocket, far: socket.socket) -> None:
    with secured, far:
        try:
            _exchange(secured, far)
        except OSError as exc:
            logger.warning("A tunnel through an https proxy broke off: %s", exc)
            # Closed with a reset, so the near end never takes a broken tunnel for a clean end.
            far.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))


class _Flow:
    """One direction of the bridge, with the bytes it has read and not yet passed on."""

    def __init__(self, source: socket.socket, sink: socket.socket) -> None:
        self._source = source
        self._sink = sink
        self._held = b""
        self.ended = False

    def step(self, waits: dict[socket.socket, int]) -> bool:
        """Pass on what there is, or enter in ``waits`` what the flow waits for; say whether bytes moved."""
        acting, awaited = self._source, selectors.EVENT_READ
        try:
            if not self._held:
                self._held = self._source.recv(_CHUNK_BYTES)
                if not self._held:
                    self.ended = True
                    return False
            acting, awaited = self._sink, selectors.EVENT_WRITE
            self._held = self._held[self._sink.send(self._held) :]
        except ssl.SSLWantReadError:
            waits[acting] |= selectors.EVENT_READ
        except ssl.SSLWantWriteError:
            waits[acting] |= selectors.EVENT_WRITE
        except BlockingIOError:
            waits[acting] |= awaited
        else:
            return True
        return False


def _exchange(secured: ssl.SSLSocket, far: socket.socket) -> None:
    secured.setblocking(False)
    far.setblocking(False)
    flows = (_Flow(far, secured), _Flow(secured, far))
    while True:
        waits: dict[socket.socket, int] = {secured: 0, far: 0}
        moved = [flow.step(waits) for flow in flows]
        if any(flow.ended for flow in flows):
            return
        if not any(moved):
            _wait(waits)


def _wait(waits: dict[socket.socket, int]) -> None:
    with selectors.PollSelector() as selector:
        for sock, events in waits.items():
            if events:
                selector.register(sock, events)
        selector.select()
