"""The holder's delivery and the engine's, with the relay's own process between them."""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.codec import frame_id
from tai42_agents.claude_code.engine.delivery import Acknowledged, Delivery
from tai42_agents.claude_code.engine.engine_socket import EngineSocket
from tai42_agents.claude_code.engine.protocol import (
    CallFrame,
    CallResultFrame,
    EngineEvent,
    EventFrame,
    KeptDownFrame,
    TakenFrame,
)
from tai42_agents.claude_code.kind.life import NOTHING_ACKNOWLEDGED
from tai42_agents.claude_code.kind.relay import RelaySettings

from ._engine_home import ENGINE_ID, SDK_VERSION, EngineHome
from ._kind_engine import Hold
from ._session_runtime_fake import FakeExecHandle, FakeSessionRuntime, FakeSessionSandbox
from ._waits import DEADLINE_SECONDS

FRAME_MAX_BYTES = 20_000
#: A relay has room for three calls of ``NEAR_BOUND`` beside its ``hello``.
SETTINGS = RelaySettings(
    frame_max_bytes=FRAME_MAX_BYTES, exec_output_bytes=3 * FRAME_MAX_BYTES, exec_timeout_seconds=DEADLINE_SECONDS
)
NEAR_BOUND = "x" * (FRAME_MAX_BYTES - 1000)


class Engine:
    """The engine's delivery behind its socket, in the working directory; ``answered`` is what it keeps no more."""

    def __init__(self) -> None:
        self.answered: list[Acknowledged] = []
        self.delivery = Delivery(engine_id=ENGINE_ID, max_body_bytes=FRAME_MAX_BYTES, workspace=Path())
        self.socket = EngineSocket(
            Path(),
            engine_id=ENGINE_ID,
            sdk_version=SDK_VERSION,
            delivery=self.delivery,
            handler=self,
            close_timeout_seconds=DEADLINE_SECONDS,
        )

    def open_turn(self) -> int | None:
        return 1

    def acknowledged(self, acknowledged: Acknowledged) -> None:
        self.answered.append(acknowledged)

    def take(self, frame: KeptDownFrame) -> None:
        self.delivery.reply(TakenFrame(id=frame.id))


class Relays:
    """Each relay the holder starts, run as the process it is in the session; ``started`` counts them."""

    def __init__(self, sandbox: FakeSessionSandbox, home: EngineHome) -> None:
        self.started = 0
        self._sandbox = sandbox
        self._home = home

    async def run(self) -> None:
        while True:
            handle = await self._sandbox.started.get()
            self.started += 1
            await self._run_one(handle)

    async def _run_one(self, handle: FakeExecHandle) -> None:
        _, *arguments = handle.call.argv
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            *arguments,
            cwd=self._home.path,
            env={**os.environ, **handle.call.env},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        assert process.stdin is not None
        assert process.stdout is not None
        down = asyncio.create_task(_copy_down(handle, process.stdin))
        try:
            while chunk := await process.stdout.read(65536):
                handle.send(chunk)
            handle.exit(await process.wait())
        finally:
            down.cancel()
            if process.returncode is None:
                process.kill()
                await process.wait()


async def _copy_down(handle: FakeExecHandle, stdin: asyncio.StreamWriter) -> None:
    with suppress(ConnectionError):  # The relay ended: what it did not read is lost with it.
        while True:
            stdin.write(await handle.written.get())
            await stdin.drain()


async def _until(condition: Callable[[], bool]) -> None:
    while not condition():
        await asyncio.sleep(0.01)


def test_calls_nobody_answers_are_handed_over_once_and_the_last_relay_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A socket's path is bounded by the kernel: it is named from the home, as the engine names it.
    monkeypatch.chdir(tmp_path)

    async def scenario(hold: Hold, engine: Engine, relays: Relays) -> None:
        calls = [
            engine.delivery.send(
                lambda seq: CallFrame(seq=seq, turn=1, call_id=f"c{seq}", name="t", arguments={"text": NEAR_BOUND})
            )
            for _ in range(7)
        ]
        await hold.delivery.open(NOTHING_ACKNOWLEDGED, SETTINGS)
        await _until(lambda: len(hold.acted) >= len(calls))
        assert hold.acted == calls
        assert relays.started == 3

        event = engine.delivery.send(
            lambda seq: EventFrame(seq=seq, turn=1, event=EngineEvent(name="message", data={"text": "new"}))
        )
        await _until(lambda: len(engine.answered) == 1)
        result = CallResultFrame(call_id=calls[0].call_id, ok=True, result=1)
        await hold.delivery.answer(frame_id(ENGINE_ID, calls[0].seq), result)
        await _until(lambda: len(engine.answered) == 2)

        assert [answered.frame for answered in engine.answered] == [event, calls[0]]
        assert hold.acted == [*calls, event]
        assert relays.started == 3
        assert hold.reports == []

    async def play() -> None:
        hold, engine = Hold(FakeSessionRuntime()), Engine()
        relays = Relays(hold.sandbox, EngineHome(tmp_path))
        await engine.socket.listen()
        running = asyncio.create_task(relays.run())
        try:
            async with asyncio.timeout(DEADLINE_SECONDS):
                await scenario(hold, engine, relays)
        finally:
            await hold.delivery.close()
            running.cancel()
            await asyncio.wait([running])
            await engine.socket.close()

    asyncio.run(play())
