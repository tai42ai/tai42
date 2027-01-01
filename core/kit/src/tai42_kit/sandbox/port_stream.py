"""An httpcore network backend whose connections reach a port inside a sandbox session.

A session publishes no port. Each connection is a relay: an exec of the session running a small
Python program, which connects to the port on the session's own loopback and copies bytes between
that socket and its standard input and output until either side closes. The relay needs ``python3``
in the session's image.

A pool over :class:`PortBackend` speaks plain HTTP to one session, the port named by the request's
URL, its host unread::

    httpcore.AsyncConnectionPool(network_backend=PortBackend(session))
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any, Final, override

import httpcore
from tai42_contract.sandbox import SandboxError, SandboxExecHandle, SandboxStreamExit, SessionSandbox

from tai42_kit.sandbox.exec_kill import KILL_TIMEOUT_SECONDS
from tai42_kit.utils.uncancellable_wait import finish_after_failure, finish_through_cancellation

# The relay's exit status where nothing listens on the port: none that Python itself ends with.
_PORT_CLOSED_STATUS: Final = 3

# The first byte of a relay's output, written once it is connected and no part of the connection's bytes.
_CONNECTED: Final = b"+"

# Each direction has a thread, so a peer that stops reading holds up its own direction alone. A send the
# port refuses ends the sending thread alone. A receive the port resets ends the relay with Python's own
# failure status.
_RELAY: Final = f"""\
import os, socket, sys, threading

try:
    port = socket.create_connection(("127.0.0.1", int(sys.argv[1])))
except ConnectionRefusedError:
    sys.exit({_PORT_CLOSED_STATUS})
port.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

def send():
    while data := os.read(0, 65536):
        try:
            port.sendall(data)
        except OSError:
            return
    os._exit(0)

output = sys.stdout.buffer
output.write({_CONNECTED!r})
output.flush()
threading.Thread(target=send, daemon=True).start()
while data := port.recv(65536):
    output.write(data)
    output.flush()
os._exit(0)
"""


def _relay_argv(port: int) -> tuple[str, ...]:
    """The relay's command; isolated, so no file of the directory it runs in stands in for a module it imports."""
    return ("python3", "-I", "-S", "-c", _RELAY, str(port))


class PortClosedError(httpcore.ConnectError):
    """Nothing listens on the port: the relay ran in the session and its connection was refused."""


@contextmanager
def _raised_as(failed: type[httpcore.NetworkError], timed_out: type[httpcore.TimeoutException]) -> Iterator[None]:
    """Raise a sandbox failure as ``failed`` and a passed timeout as ``timed_out``."""
    try:
        yield
    except SandboxError as error:
        raise failed(str(error)) from error
    except TimeoutError as error:
        raise timed_out(str(error)) from error


class PortBackend(httpcore.AsyncNetworkBackend):
    """Opens each connection as a relay in one session."""

    def __init__(self, session: SessionSandbox) -> None:
        """Reach the ports of ``session``."""
        self._session = session

    @override
    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        """Start a relay to ``port`` and return its stream once it is connected; only ``port`` and ``timeout`` are read.

        Raises:
            PortClosedError: Nothing listens on the port.
            httpcore.ConnectError: The relay could not be started, or ended before it was connected.
            httpcore.ConnectTimeout: ``timeout`` passed first.
        """
        with _raised_as(httpcore.ConnectError, httpcore.ConnectTimeout):
            async with asyncio.timeout(timeout):
                relay = await self._session.exec_start(_relay_argv(port), timeout_seconds=None)
                stream = _PortStream(relay, port)
                try:
                    await stream.connected()
                except BaseException as failed:
                    await finish_after_failure(
                        stream.end(),
                        failed,
                        timeout_seconds=KILL_TIMEOUT_SECONDS,
                        what=f"the kill of the relay to port {port}",
                    )
                return stream


class _PortStream(httpcore.AsyncNetworkStream):
    """One relay's connection.

    The relay's next output is always being waited for, one item ahead of the reads: an idle connection
    whose relay ended is known as ended with no read, and a relay no one reads is held up by its own exec.
    """

    def __init__(self, relay: SandboxExecHandle, port: int) -> None:
        """Carry the connection of the started ``relay`` to ``port``."""
        self._relay = relay
        self._port = port
        self._output = relay.output
        self._stderr = bytearray()
        self._unread = b""
        self._arriving = asyncio.create_task(self._receive())

    async def connected(self) -> None:
        """Wait until the relay is connected; raise httpcore's connect error where it ends first."""
        item = await self._next_item()
        if isinstance(item, SandboxStreamExit):
            if item.exit_code == _PORT_CLOSED_STATUS:
                raise PortClosedError(f"nothing listens on port {self._port} in the sandbox session")
            raise httpcore.ConnectError(self._ended(item))
        self._unread = item.removeprefix(_CONNECTED)

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        """The next bytes of the connection, at most ``max_bytes``; ``b""`` once it is closed.

        A relay that ended any other way than by the connection's close raises ``httpcore.ReadError``.
        """
        if not self._unread:
            with _raised_as(httpcore.ReadError, httpcore.ReadTimeout):
                async with asyncio.timeout(timeout):
                    item = await self._next_item()
            if isinstance(item, SandboxStreamExit):
                if item.exit_code != 0:
                    raise httpcore.ReadError(self._ended(item))
                return b""
            self._unread = item
        data, self._unread = self._unread[:max_bytes], self._unread[max_bytes:]
        return data

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        """Send ``buffer`` whole."""
        if not buffer:
            return
        with _raised_as(httpcore.WriteError, httpcore.WriteTimeout):
            async with asyncio.timeout(timeout):
                await self._relay.write_stdin(buffer)

    async def aclose(self) -> None:
        """End the relay, through a cancellation of the caller; a relay that cannot be ended raises."""
        try:
            await finish_through_cancellation(self.end(), what=f"the kill of the relay to port {self._port}")
        except SandboxError as error:
            raise httpcore.NetworkError(str(error)) from error

    def get_extra_info(self, info: str) -> Any:
        """Whether a read would return at once for ``is_readable``, the relay's end included; ``None`` for the rest."""
        if info == "is_readable":
            return bool(self._unread) or self._arriving.done()
        return None

    async def end(self) -> None:
        """Stop reading the relay and kill it."""
        self._arriving.cancel()
        await asyncio.gather(self._arriving, return_exceptions=True)
        await self._relay.kill()

    async def _next_item(self) -> bytes | SandboxStreamExit:
        """Take the item that is arriving and wait for the one after it; the relay's end stays the next item."""
        await asyncio.wait([self._arriving])
        if self._arriving.cancelled():
            raise httpcore.ReadError(f"the connection to port {self._port} was closed")
        item = self._arriving.result()
        if isinstance(item, bytes):
            self._arriving = asyncio.create_task(self._receive())
        return item

    async def _receive(self) -> bytes | SandboxStreamExit:
        """The relay's next bytes, or its exit; what it writes to its stderr is kept for the error of its end."""
        async for item in self._output:
            if isinstance(item, SandboxStreamExit):
                return item
            if item.stream == "stderr":
                self._stderr += item.data
            elif item.data:
                return item.data
        raise SandboxError(f"the relay to port {self._port} ended its output with no exit status")

    def _ended(self, end: SandboxStreamExit) -> str:
        said = self._stderr.decode("utf-8", "replace").strip()
        return f"the relay to port {self._port} ended with status {end.exit_code}" + (f": {said}" if said else "")
