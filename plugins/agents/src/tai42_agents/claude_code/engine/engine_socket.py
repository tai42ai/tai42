"""The daemon's socket: one connection at a time, from its ``attach`` and ``hello`` to its end.

A connection's end loses nothing and ends nothing: what it did not carry is the delivery's to present on
the next. What cannot be read of one ends the engine, with a ``fatal`` as the connection's last frame.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from pathlib import Path
from typing import Final, Protocol

from .codec import ProtocolFault, read_down_frame, write_down_frame
from .delivery import Acknowledged, Delivery
from .protocol import ABSENT, AttachFrame, DownFrame, FatalFrame, HelloFrame, KeptDownFrame, StartFrame

SOCKET_NAME: Final = "engine.sock"

_logger = logging.getLogger(__name__)


class FrameHandler(Protocol):
    """What the engine does of the holder's frames; each member returns at once, longer work a task of its own."""

    def open_turn(self) -> int | None:
        """The platform's number of the turn that is open, for the ``hello`` after an ``attach``."""
        ...

    def acknowledged(self, acknowledged: Acknowledged) -> None:
        """Act on the holder's answer to an up frame."""
        ...

    def take(self, frame: KeptDownFrame) -> None:
        """Act on a frame that is new, and have the delivery ``reply`` to it."""
        ...


class EngineSocket:
    """The socket in the engine's home, and the connection it holds."""

    def __init__(
        self,
        engine_home: Path,
        *,
        engine_id: str,
        sdk_version: str,
        delivery: Delivery,
        handler: FrameHandler,
        close_timeout_seconds: float,
    ) -> None:
        """Build the socket, listening from ``listen`` on; made under the running loop."""
        self._path = engine_home / SOCKET_NAME
        self._engine_id = engine_id
        self._sdk_version = sdk_version
        self._delivery = delivery
        self._handler = handler
        self._close_timeout_seconds = close_timeout_seconds
        self._server: asyncio.Server | None = None
        self._connection: tuple[asyncio.StreamWriter, asyncio.Task[None]] | None = None
        #: Raises what a connection was ended by, a ``ProtocolFault`` or a failure of the handler's.
        self.fault: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    async def listen(self) -> None:
        """Accept connections, in the place of a socket file a dead daemon left."""
        self._server = await asyncio.start_unix_server(self._join, self._path)

    async def close(self, last: FatalFrame | None = None) -> None:
        """Accept no more, write ``last``, and return once the connection has what was written to it."""
        if self._server is not None:
            self._server.close()
        if self._connection is None:
            return
        writer, conversation = self._connection
        if last is not None:
            writer.write(self._delivery.bytes_of(last))
        self._leave(writer, conversation)
        try:
            # A relay that is gone takes no more of this engine life's, and its holder reads the life's end.
            with suppress(ConnectionError):
                async with asyncio.timeout(self._close_timeout_seconds):
                    await writer.wait_closed()
        except TimeoutError:
            _logger.warning("the relay did not read the engine's last frames")
            writer.transport.abort()

    def _join(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._connection is not None:
            self._leave(*self._connection)
        conversation = asyncio.create_task(self._converse(reader, writer))
        conversation.add_done_callback(self._report_fault)
        self._connection = writer, conversation

    def _leave(self, writer: asyncio.StreamWriter, conversation: asyncio.Task[None]) -> None:
        """End the connection in one step, so that nothing of it runs once another is there."""
        conversation.cancel()
        self._disconnect(writer)

    def _disconnect(self, writer: asyncio.StreamWriter) -> None:
        self._delivery.disconnect()
        writer.close()
        self._connection = None

    def _report_fault(self, conversation: asyncio.Task[None]) -> None:
        if conversation.cancelled() or self.fault.done():
            return
        error = conversation.exception()
        if error is not None:
            self.fault.set_exception(error)

    async def _converse(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        first = await _read(reader)
        if first is not None:
            self._attach(first, writer)
            while (frame := await _read(reader)) is not None:
                self._receive(frame)
        self._disconnect(writer)

    def _attach(self, frame: DownFrame, writer: asyncio.StreamWriter) -> None:
        if not isinstance(frame, AttachFrame):
            raise ProtocolFault(f"a connection's first frame is {frame.type}, not attach", write_down_frame(frame))
        for acknowledged in self._delivery.attach(frame):
            self._handler.acknowledged(acknowledged)
        turn = self._handler.open_turn()
        hello = HelloFrame(
            engine_id=self._engine_id,
            sdk_version=self._sdk_version,
            state="idle" if turn is None else "mid_turn",
            turn=ABSENT if turn is None else turn,
            unanswered=self._delivery.unanswered(),
        )
        self._delivery.present(hello, writer.write)

    def _receive(self, frame: DownFrame) -> None:
        if isinstance(frame, AttachFrame | StartFrame):
            raise ProtocolFault(f"{frame.type} inside a connection", write_down_frame(frame))
        if isinstance(frame, KeptDownFrame):
            if self._delivery.take(frame):
                self._handler.take(frame)
            return
        acknowledged = self._delivery.acknowledge(frame)
        if acknowledged is not None:
            self._handler.acknowledged(acknowledged)


async def _read(reader: asyncio.StreamReader) -> DownFrame | None:
    """The next frame, or ``None`` at the connection's end, a relay that was killed being one."""
    try:
        return await read_down_frame(reader)
    except ConnectionError:
        return None
