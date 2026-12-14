"""One engine's life: from its socket's listen to its shutdown or its ``fatal``."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

from engine.codec import ProtocolFault
from engine.protocol import (
    ABSENT,
    EngineTurnFrame,
    FatalFrame,
    FrameError,
    HelloFrame,
    ShutdownResultFrame,
    StartFrame,
    TurnDoneFrame,
)

from tai42_e2e_fixtures.scripted_engine.connection import Connection
from tai42_e2e_fixtures.scripted_engine.delivery import Delivery
from tai42_e2e_fixtures.scripted_engine.engine import ScriptedEngine
from tai42_e2e_fixtures.scripted_engine.paths import socket_path
from tai42_e2e_fixtures.scripted_engine.received import ReceivedFrames


class Daemon:
    """The daemon of one life. Made inside its event loop."""

    def __init__(self, *, home: Path, start: StartFrame, sdk_version: str, workspace: Path) -> None:
        """Mint the life's id, with no socket yet."""
        self._home = home
        self._engine_id = str(uuid.uuid4())
        self._sdk_version = sdk_version
        self._delivery = Delivery(engine_id=self._engine_id, max_body_bytes=start.frame_max_bytes, workspace=workspace)
        self._received = ReceivedFrames(self._delivery)
        self._connection = Connection(delivery=self._delivery, received=self._received, hello=self._hello)
        self._engine = ScriptedEngine(
            home=home,
            engine_id=self._engine_id,
            start=start,
            delivery=self._delivery,
            received=self._received,
            connection=self._connection,
        )

    async def live(
        self,
        play: Callable[[ScriptedEngine], Awaitable[None]],
        *,
        listening: Callable[[], None],
        owed: Callable[[], list[FrameError]],
    ) -> int:
        """Listen, play the case and end; the process's exit code."""
        server = await asyncio.start_unix_server(self._connection.serve, socket_path(self._home))
        listening()
        try:
            await self._connection.unless_fault(self._play_until_shutdown(play))
            errors = owed()
            await self._connection.unless_fault(self._received.wait_until_all_answered())
        except Exception as error:
            server.close()
            # A protocol fault's text names the fault and what was read.
            text = str(error) if isinstance(error, ProtocolFault) else f"{type(error).__name__}: {error}"
            await self._connection.finish(FatalFrame(message=text))
            return 1
        server.close()
        for shutdown in self._received.shutdowns:
            self._delivery.reply(shutdown, _shutdown_result(shutdown.id, errors))
        await self._connection.finish()
        return 0

    async def _play_until_shutdown(self, play: Callable[[ScriptedEngine], Awaitable[None]]) -> None:
        """Play the case; return at the shutdown, the case cancelled and its open turn ended."""
        playing = asyncio.ensure_future(play(self._engine))
        shutdown = asyncio.ensure_future(self._received.shutdown_asked.wait())
        await asyncio.wait([playing, shutdown], return_when=asyncio.FIRST_COMPLETED)
        if playing.done():
            playing.result()
        await shutdown
        playing.cancel()
        await asyncio.wait([playing])
        if not playing.cancelled():
            playing.result()
        # A turn the engine asked for and no one opened ends with the engine.
        for unopened in self._delivery.kept(EngineTurnFrame):
            self._delivery.discard(unopened)
        turn = self._received.open_turn
        if turn is not None and all(done.turn != turn for done in self._delivery.kept(TurnDoneFrame)):
            self._delivery.send(lambda seq: TurnDoneFrame(seq=seq, turn=turn))

    def _hello(self) -> HelloFrame:
        turn = self._received.open_turn
        return HelloFrame(
            engine_id=self._engine_id,
            sdk_version=self._sdk_version,
            state="idle" if turn is None else "mid_turn",
            turn=ABSENT if turn is None else turn,
        )


def _shutdown_result(shutdown_id: str, errors: list[FrameError]) -> ShutdownResultFrame:
    if errors:
        return ShutdownResultFrame(id=shutdown_id, errors=errors)
    return ShutdownResultFrame(id=shutdown_id, ok=True)
