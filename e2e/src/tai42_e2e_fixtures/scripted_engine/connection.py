"""The daemon's one connection: the relay that joined last."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Coroutine
from typing import Any

from engine.codec import read_down_frame
from engine.protocol import AttachFrame, FatalFrame, HelloFrame, KeptDownFrame

from tai42_e2e_fixtures.scripted_engine.delivery import Delivery
from tai42_e2e_fixtures.scripted_engine.received import ReceivedFrames


class Connection:
    """Serves the relay that joined last; a join ends the one before."""

    def __init__(self, *, delivery: Delivery, received: ReceivedFrames, hello: Callable[[], HelloFrame]) -> None:
        """Start with no relay joined; ``hello`` makes the first frame of each connection."""
        self._delivery = delivery
        self._received = received
        self._hello = hello
        self._writer: asyncio.StreamWriter | None = None
        self._lost: list[type[KeptDownFrame]] = []
        self._fault: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Speak with one relay until it, or another's join, ends the connection."""
        self.end()
        self._writer = writer
        try:
            await self._converse(reader, writer)
        except ConnectionError:
            # The relay was killed: the connection ends as at a relay's own end, every frame still kept.
            pass
        except Exception as fault:
            if not self._fault.done():
                self._fault.set_exception(fault)
            return
        if self._writer is writer:
            self.end()

    async def unless_fault(self, act: Coroutine[Any, Any, None]) -> None:
        """Run ``act`` to its end, or raise what the daemon could not read or act on meanwhile."""
        acting = asyncio.ensure_future(act)
        await asyncio.wait([acting, self._fault], return_when=asyncio.FIRST_COMPLETED)
        (self._fault if self._fault.done() else acting).result()

    def end(self) -> None:
        """End the connection, what was written to it still delivered."""
        self._delivery.close()
        if self._writer is not None:
            self._writer.close()
            self._writer = None

    async def finish(self, fatal: FatalFrame | None = None) -> None:
        """End the life's last connection, with its ``fatal`` where there is one; return once all is delivered."""
        writer = self._writer
        if writer is not None and fatal is not None:
            writer.write(self._delivery.encode(fatal))
        self.end()
        if writer is not None:
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    def write_raw(self, data: bytes) -> None:
        """Write bytes that need be no frame."""
        if self._writer is None:
            raise RuntimeError("no relay is joined to write to")
        self._writer.write(data)

    def lose_next(self, kind: type[KeptDownFrame]) -> None:
        """End the connection at the next frame of ``kind`` in the place of reading it, as if it ended before."""
        self._lost.append(kind)

    async def _converse(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        first = await read_down_frame(reader)
        if first is None:
            return
        if not isinstance(first, AttachFrame):
            raise TypeError(f"a relay's first frame is attach, not {first.type}")
        if self._writer is not writer:
            return
        self._received.attach(first)
        self._delivery.open(self._hello(), writer.write)
        while (frame := await read_down_frame(reader)) is not None:
            if self._writer is not writer:
                return
            for kind in self._lost:
                if isinstance(frame, kind):
                    self._lost.remove(kind)
                    self.end()
                    return
            self._received.receive(frame)
