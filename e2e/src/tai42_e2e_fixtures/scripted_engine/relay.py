"""The daemon's socket from its clients' side: the relay an exec runs, and the question whether a daemon answers."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Final

from engine.codec import (
    ProtocolFault,
    frame_bytes,
    read_body,
    write_down_frame,
    write_up_frame,
)
from engine.protocol import AttachFrame, RelayEndFrame
from engine.relay import OUTPUT_BOUND_VARIABLE

from tai42_e2e_fixtures.scripted_engine.paths import socket_path

_READ_BYTES: Final = 65536


async def daemon_answers(home: Path) -> bool:
    """Whether a daemon answers on the home's socket; asking ends the relay it had."""
    try:
        reader, writer = await asyncio.open_unix_connection(socket_path(home))
    except (FileNotFoundError, ConnectionRefusedError):
        return False
    try:
        writer.write(write_down_frame(AttachFrame(acknowledged=None, turn=None, asks=[])))
        # Every connection opens with the daemon's ``hello``.
        return await read_body(reader) is not None
    except ConnectionError:
        return False
    finally:
        writer.close()


async def run_relay(home: Path) -> int:
    """Copy frames between this process's stdio and the daemon's socket until either ends; the exit code.

    The relay ends before its output would pass the bound its environment gives, with ``relay_end`` in the
    place of the frame that would take it there.
    """
    output_max_bytes = int(os.environ[OUTPUT_BOUND_VARIABLE])
    try:
        reader, writer = await asyncio.open_unix_connection(socket_path(home))
    except (FileNotFoundError, ConnectionRefusedError) as refusal:
        print(f"no engine answers: {type(refusal).__name__}: {refusal}", file=sys.stderr)
        return 1
    copies = [
        asyncio.create_task(_copy_down(writer)),
        asyncio.create_task(_copy_up(reader, output_max_bytes)),
    ]
    done, _ = await asyncio.wait(copies, return_when=asyncio.FIRST_COMPLETED)
    for copy in done:
        copy.result()
    return 0


async def _copy_down(writer: asyncio.StreamWriter) -> None:
    stdin = asyncio.StreamReader()
    await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(stdin), sys.stdin)
    while data := await stdin.read(_READ_BYTES):
        try:
            writer.write(data)
            await writer.drain()
        except ConnectionError:
            return


async def _copy_up(reader: asyncio.StreamReader, output_max_bytes: int) -> None:
    end = write_up_frame(RelayEndFrame(), max_body_bytes=output_max_bytes, store=_no_spill)
    written = 0
    while True:
        try:
            body = await read_body(reader)
        except ProtocolFault as fault:
            # The holder is the one to report what it cannot read.
            await _write_output(fault.read)
            return
        except ConnectionError:
            return
        if body is None:
            return
        frame = frame_bytes(body)
        if written + len(frame) + len(end) > output_max_bytes:
            await _write_output(end)
            return
        await _write_output(frame)
        written += len(frame)


def _no_spill(path: str, _payload: bytes) -> None:
    raise AssertionError(f"a relay_end has no payload to spill to {path}")


async def _write_output(data: bytes) -> None:
    # In a thread: a holder that reads late holds up the frames it is sent, never those it sends.
    await asyncio.to_thread(_write_all, data)


def _write_all(data: bytes) -> None:
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
