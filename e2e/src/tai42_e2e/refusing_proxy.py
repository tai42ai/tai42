"""A thread-hosted HTTP proxy that refuses every request it is given.

A process whose proxy variables name it reaches no host but the ones its ``NO_PROXY`` exempts: a ``CONNECT`` and a
plain request alike are answered ``403`` and the connection closed, as on a host with no network.
"""

from __future__ import annotations

import socketserver
import threading

#: The answer to every request.
REFUSAL = b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"

# The most of a request's head read before it is answered.
_HEAD_MAX_BYTES = 65536


class _RefusingHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        received = b""
        while b"\r\n\r\n" not in received and len(received) < _HEAD_MAX_BYTES:
            chunk = self.request.recv(4096)
            if not chunk:
                return
            received += chunk
        self.request.sendall(REFUSAL)


class _RefusingServer(socketserver.ThreadingTCPServer):
    daemon_threads = True


class RefusingProxy:
    """A proxy listening on ``host`` that answers every request ``403``."""

    def __init__(self, host: str = "127.0.0.1") -> None:
        self.host = host
        self._server = _RefusingServer((host, 0), _RefusingHandler)
        self.port: int = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


__all__ = ["REFUSAL", "RefusingProxy"]
