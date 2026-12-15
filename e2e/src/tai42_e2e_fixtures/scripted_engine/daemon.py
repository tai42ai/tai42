"""One engine's life as a case plays it, run by the engine's own socket, delivery and shutdown."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable

from engine.delivery import Delivery
from engine.engine_socket import EngineSocket
from engine.life import live
from engine.protocol import ShutdownFrame, StartFrame
from engine.shutdown import Shutdown

from tai42_e2e_fixtures.scripted_engine.case import EngineCase
from tai42_e2e_fixtures.scripted_engine.engine import ScriptedEngine
from tai42_e2e_fixtures.scripted_engine.owed_steps import scripted_redaction
from tai42_e2e_fixtures.scripted_engine.paths import ENGINE_HOME
from tai42_e2e_fixtures.scripted_engine.received import ReceivedFrames


class CaseLife:
    """The daemon of one life: the case's script in the place of the engine's Claude Code. Made inside its loop."""

    def __init__(self, case: EngineCase, start: StartFrame) -> None:
        """Mint the life's id and build its parts, with no socket listening yet."""
        engine_id = str(uuid.uuid4())
        self._case = case
        self._start = start
        self._delivery = Delivery(engine_id=engine_id, max_body_bytes=start.frame_max_bytes, workspace=case.workspace)
        self._received = ReceivedFrames(self._delivery, take_shutdown=self._take_shutdown)
        self._engine = ScriptedEngine(
            home=ENGINE_HOME, engine_id=engine_id, start=start, delivery=self._delivery, received=self._received
        )
        self._shutdown = Shutdown(
            engine_home=ENGINE_HOME,
            delivery=self._delivery,
            end_acts=self._end_play,
            disconnect=_no_claude_code,
            end_turn=self._engine.end_open_turn,
            redact_owed=scripted_redaction(ENGINE_HOME, case.rewrite_transcript),
        )
        self._socket = EngineSocket(
            ENGINE_HOME,
            engine_id=engine_id,
            sdk_version=case.sdk_version,
            delivery=self._delivery,
            handler=self._received,
            close_timeout_seconds=start.exec_timeout_seconds,
        )
        self._playing: asyncio.Future[None] | None = None

    async def live(self, listening: Callable[[], None]) -> None:
        """Listen, play the case until its shutdown is answered, and end."""
        await live(ENGINE_HOME, self._start, self._socket, self._run, listening)

    async def _run(self) -> None:
        """Play the case; what it raises ends the engine, and a shutdown cancels it."""
        playing = self._playing = asyncio.ensure_future(self._case.play(self._engine))
        ending = asyncio.create_task(self._shutdown.run())
        try:
            done, _ = await asyncio.wait({playing, ending}, return_when=asyncio.FIRST_COMPLETED)
            # A script the shutdown cancelled ends with the shutdown, which goes on.
            if ending not in done and not playing.cancelled():
                playing.result()
            await ending
        finally:
            ending.cancel()
            playing.cancel()

    def _take_shutdown(self, frame: ShutdownFrame) -> None:
        self._shutdown.take(frame)

    async def _end_play(self) -> None:
        """Cancel the case's script, and return once it ended; one that outlives its cancel keeps the daemon up."""
        if self._playing is None:
            return
        self._playing.cancel()
        await asyncio.wait({self._playing})
        if not self._playing.cancelled():
            self._playing.result()


async def _no_claude_code() -> None:
    """A case runs no Claude Code to disconnect."""
