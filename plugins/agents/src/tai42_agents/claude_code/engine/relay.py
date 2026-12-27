"""The relay: the holder's process that joins the daemon's socket and copies frames both ways.

Before the up frame that would take its stdout past the bound it is given, it writes ``relay_end`` in that
frame's place and ends, and the daemon presents the frame on the next relay.
"""

from __future__ import annotations

import asyncio
import os
import socket
import sys
from contextlib import suppress
from pathlib import Path
from typing import Final

from .codec import ProtocolFault, frame_bytes, read_body, write_up_frame
from .engine_socket import SOCKET_NAME
from .env_prefix import ENV_PREFIX
from .protocol import RelayEndFrame

OUTPUT_BOUND_VARIABLE: Final = f"{ENV_PREFIX}EXEC_OUTPUT_BYTES"

#: The exit status of a relay no daemon accepted: no engine lives on the home.
EXIT_NO_DAEMON: Final = 3

_CHUNK_BYTES: Final = 65536
# The frame has no payload, so nothing is stored.
_RELAY_END: Final = write_up_frame(RelayEndFrame(), max_body_bytes=0, store={}.__setitem__)


def relay(engine_home: Path) -> int:
    """Copy between this process's stdio and the daemon until either side ends; the process's exit status."""
    max_output_bytes = int(os.environ[OUTPUT_BOUND_VARIABLE])
    daemon = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        daemon.connect(str(engine_home / SOCKET_NAME))
    except (FileNotFoundError, ConnectionRefusedError) as error:
        sys.stderr.write(f"no engine answers on this home: {type(error).__name__}: {error}\n")
        daemon.close()
        return EXIT_NO_DAEMON
    asyncio.run(_copy(daemon, max_output_bytes))
    return 0


async def _copy(daemon: socket.socket, max_output_bytes: int) -> None:
    # Written to through a descriptor of its own: a write the daemon's end refuses must not close the one
    # that still holds the daemon's last frames.
    to_daemon = daemon.dup()
    to_daemon.setblocking(False)
    from_daemon = asyncio.StreamReader()
    daemon_transport, _ = await asyncio.get_running_loop().create_unix_connection(
        lambda: _ResetIsTheEnd(from_daemon), sock=daemon
    )
    from_holder, holder_input = await _open_stdin()
    to_holder = await _open_stdout()
    up = asyncio.create_task(_copy_up(from_daemon, to_holder, max_output_bytes))
    down = asyncio.create_task(_copy_down(from_holder, to_daemon))
    await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
    if down.done() and not down.result():
        await asyncio.wait({up})
    if up.done():
        up.result()
    up.cancel()
    down.cancel()
    await asyncio.wait({up, down})
    daemon_transport.close()
    to_daemon.close()
    holder_input.close()
    to_holder.close()
    # What a holder that is gone did not read is presented to the next.
    with suppress(ConnectionError):
        await to_holder.wait_closed()


class _ResetIsTheEnd(asyncio.StreamReaderProtocol):
    """A reader's protocol to which a reset ends the stream: as an error, it would hide what is read and not taken."""

    def connection_lost(self, exc: Exception | None) -> None:
        super().connection_lost(None if isinstance(exc, ConnectionError) else exc)


async def _copy_up(from_daemon: asyncio.StreamReader, to_holder: asyncio.StreamWriter, max_output_bytes: int) -> None:
    """Copy the daemon's frames whole, to the end of either side or to the bound."""
    written = 0
    readable = True
    while readable:
        try:
            body = await read_body(from_daemon)
            if body is None:
                return
            data = frame_bytes(body)
        except ProtocolFault as fault:
            # The holder's reader is the one that reports it.
            data = fault.read
            readable = False
        if written + len(data) + len(_RELAY_END) > max_output_bytes:
            data = _RELAY_END
            readable = False
        written += len(data)
        to_holder.write(data)
        try:
            await to_holder.drain()
        except ConnectionError:
            return


async def _copy_down(from_holder: asyncio.StreamReader, to_daemon: socket.socket) -> bool:
    """Copy the holder's bytes as they come; whether it was the holder that ended, and not the daemon."""
    loop = asyncio.get_running_loop()
    while chunk := await from_holder.read(_CHUNK_BYTES):
        try:
            await loop.sock_sendall(to_daemon, chunk)
        except ConnectionError:
            return False
    return True


async def _open_stdin() -> tuple[asyncio.StreamReader, asyncio.ReadTransport]:
    reader = asyncio.StreamReader()
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin
    )
    return reader, transport


async def _open_stdout() -> asyncio.StreamWriter:
    loop = asyncio.get_running_loop()
    transport, protocol = await loop.connect_write_pipe(
        lambda: asyncio.StreamReaderProtocol(asyncio.StreamReader()), sys.stdout
    )
    return asyncio.StreamWriter(transport, protocol, None, loop)
