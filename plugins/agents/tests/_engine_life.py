"""One engine life of a test's own, between its holder's connection and a scripted Claude Code.

The life is on the working directory, which the test moves to a directory of its own.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

from tai42_agents.claude_code.engine import composition, tai_engine
from tai42_agents.claude_code.engine.codec import read_up_frame, write_down_frame
from tai42_agents.claude_code.engine.engine_socket import EngineSocket
from tai42_agents.claude_code.engine.life import live
from tai42_agents.claude_code.engine.protocol import (
    AckFrame,
    AttachFrame,
    ConnectionSignin,
    CredentialsFrame,
    DownFrame,
    EngineTurnFrame,
    EventFrame,
    SettingSignin,
    StartFrame,
    TakenFrame,
    TurnDoneFrame,
    TurnOpenedFrame,
    UpFrame,
)

from . import _claude_sdk_frames as frames
from ._claude_sdk_fake import Disconnected, Queried, ScriptedClaude
from ._claude_turn_engine import turn_frame
from ._engine_home import ENGINE_ID, SDK_VERSION, start_frame
from ._waits import DEADLINE_SECONDS, until

ATTACH = AttachFrame(acknowledged=None, turn=None, asks=[], held=[])
#: Claude Code's answer to an interrupt that found no message waiting.
CANCELLED = {"still_queued": [], "cancelled": []}

MakeClient = Callable[[ScriptedClaude, ClaudeAgentOptions], ClaudeSDKClient]


class _StuckClient:
    """A client whose disconnect fails, over one that connects."""

    def __init__(self, client: ClaudeSDKClient) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    async def disconnect(self) -> None:
        await self._client.disconnect()
        raise OSError("it does not end")


def stuck(claude: ScriptedClaude, options: ClaudeAgentOptions) -> Any:
    """A client whose process does not end: its disconnect raises ``OSError("it does not end")``."""
    return _StuckClient(claude.client(options))


def credentials(id_: str, **options: Any) -> CredentialsFrame:
    return CredentialsFrame(id=id_, signin=SettingSignin(setting="A_KEY"), secret=[], options=options)


def on_login(id_: str, **options: Any) -> CredentialsFrame:
    """The credentials of a connection whose login Claude Code keeps itself."""
    signin = ConnectionSignin(way="login", label="Claude sign-in")
    return CredentialsFrame(id=id_, signin=signin, secret=[], options=options)


class Holder:
    """One connection of the holder's, which acknowledges each event and each turn's end as it reads it."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writer = writer
        self.read: list[UpFrame] = []
        self.is_acknowledging = True
        #: The paths of the payloads read from the workspace.
        self.spilled: list[str] = []
        self.reading = asyncio.create_task(self._read(reader))

    @classmethod
    async def join(cls, *sent: DownFrame) -> Holder:
        holder = cls(*await asyncio.open_unix_connection("engine.sock"))
        holder.send(*sent)
        return holder

    def send(self, *sent: DownFrame) -> None:
        self._writer.write(b"".join(write_down_frame(frame) for frame in sent))

    async def _read(self, reader: asyncio.StreamReader) -> None:
        while (frame := await read_up_frame(reader, max_body_bytes=262144, fetch=self._fetch)) is not None:
            self.read.append(frame)
            if self.is_acknowledging and isinstance(frame, EventFrame | TurnDoneFrame):
                self.send(AckFrame(seq=frame.seq))

    async def _fetch(self, path: str) -> bytes:
        self.spilled.append(path)
        return Path(path).read_bytes()

    async def next[F](self, kind: type[F], count: int = 1) -> F:
        """The ``count``-th frame of ``kind`` read on this connection."""
        await self.until(lambda: len(sent(self, kind)) >= count)
        return sent(self, kind)[count - 1]

    async def taken(self, *ids: str) -> None:
        await self.until(lambda: set(ids) <= self.taken_ids())

    async def until(self, is_so: Callable[[], object]) -> None:
        """Wait until ``is_so``, the connection standing meanwhile."""

        def is_so_or_connected() -> bool:
            if is_so():
                return True
            assert not self.reading.done(), f"the connection ended after {self.read}"
            return False

        await until(is_so_or_connected)

    def taken_ids(self) -> set[str]:
        return {frame.id for frame in self.read if isinstance(frame, TakenFrame)}

    def events(self) -> list[tuple[int, str, str]]:
        return [
            (frame.turn, frame.event.name, frame.event.data.get("text") or frame.event.data.get("message", ""))
            for frame in self.read
            if isinstance(frame, EventFrame)
        ]

    async def to_the_end(self) -> UpFrame:
        """The connection's last frame."""
        await asyncio.wait_for(self.reading, DEADLINE_SECONDS)
        return self.read[-1]

    def close(self) -> None:
        self.reading.cancel()
        self._writer.close()


class Life:
    """One engine life on the working directory, its Claude Code scripted."""

    def __init__(self, make_client: MakeClient | None = None, frame: StartFrame | None = None) -> None:
        self.claude = ScriptedClaude()
        self.clients: list[ClaudeSDKClient] = []
        self._make_client = make_client or ScriptedClaude.client
        frame = frame or start_frame()
        self.engine = composition.Engine(
            frame,
            engine_id=ENGINE_ID,
            engine_home=Path(),
            workspace=Path.cwd(),
            make_client=self._client,
            redact_owed=tai_engine.pay_owed_redaction,
        )
        engine_socket = EngineSocket(
            Path(),
            engine_id=ENGINE_ID,
            sdk_version=SDK_VERSION,
            delivery=self.engine.delivery,
            handler=self.engine,
            close_timeout_seconds=frame.exec_timeout_seconds,
        )
        Path("engine.log").touch()
        self.listening = asyncio.Event()
        self.running = asyncio.create_task(live(Path(), frame, engine_socket, self.engine.run, self.listening.set))

    def _client(self, options: ClaudeAgentOptions) -> ClaudeSDKClient:
        self.clients.append(self._make_client(self.claude, options))
        return self.clients[-1]

    async def next_message(self) -> str:
        """The uuid of the next message Claude Code is sent."""
        return (await self.claude.next(Queried)).message["uuid"]

    async def requested(self, count: int = 1) -> None:
        """Wait until Claude Code was sent ``count`` control requests."""
        await until(lambda: len(self.claude.requests) >= count)

    async def acted(self) -> None:
        """Wait until nothing the engine runs on a frame goes on."""
        await until(lambda: not self.engine._acts)

    async def acted_but_for_turn(self) -> None:
        """Wait until nothing the engine runs on a frame goes on but the turn that runs."""
        await until(lambda: len(self.engine._acts) == 1)

    def disconnects(self) -> int:
        return sum(isinstance(act, Disconnected) for act in self.claude.acts)


@asynccontextmanager
async def an_attached_life(
    make_client: MakeClient | None = None, frame: StartFrame | None = None
) -> AsyncIterator[tuple[Life, Holder]]:
    """An engine life with its holder attached and nothing placed, ended with the test."""
    life = Life(make_client, frame)
    await life.listening.wait()
    holder = await Holder.join(ATTACH)
    try:
        yield life, holder
    finally:
        holder.close()
        life.running.cancel()
        # What ended the life is asserted where a test expects an end.
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await life.running


@asynccontextmanager
async def a_life(
    make_client: MakeClient | None = None, frame: StartFrame | None = None
) -> AsyncIterator[tuple[Life, Holder]]:
    """An attached life with the credentials ``c-1`` placed."""
    async with an_attached_life(make_client, frame) as (life, holder):
        holder.send(credentials("c-1", model="one"))
        await holder.taken("c-1")
        yield life, holder


async def a_first_turn(life: Life, holder: Holder) -> None:
    """Have a Claude Code connected, by a turn that ended."""
    holder.send(turn_frame(1))
    life.claude.play(frames.result(await life.next_message()))
    await holder.next(TurnDoneFrame)


async def runs_turn(life: Life, holder: Holder, number: int) -> None:
    """Run a platform turn to its result, on whatever Claude Code the engine has for it."""
    ended = len(sent(holder, TurnDoneFrame))
    holder.send(turn_frame(number))
    life.claude.play(frames.result(await life.next_message()))
    assert (await holder.next(TurnDoneFrame, ended + 1)).turn == number


async def has_read(life: Life, *played: frames.Frame) -> None:
    """Play frames, and wait until the engine has read every one."""
    drive = life.engine._drive
    life.claude.play(frames.state_changed("running"))
    await until(lambda: not drive.is_idle)
    life.claude.play(*played, frames.state_changed("idle"))
    await until(lambda: drive.is_idle)


async def a_held_turn_left(life: Life, holder: Holder, *left: frames.Frame) -> int:
    """Have a turn of Claude Code's own that ended held, ``left`` written in it: the ``seq`` it asks by."""
    await has_read(life, *left, frames.result())
    return (await holder.next(EngineTurnFrame)).seq


async def answers_the_held_turn(life: Life, holder: Holder, *, is_refused: bool) -> None:
    """Refuse the turn Claude Code began by itself after turn 1, or open it as turn 2; then run the next turn."""
    seq = (await holder.next(EngineTurnFrame)).seq
    if is_refused:
        holder.send(TurnOpenedFrame(seq=seq, error="turn 1 ran since the event"))
    else:
        holder.send(TurnOpenedFrame(seq=seq, turn=2))
        await holder.next(TurnDoneFrame, 2)
    await runs_turn(life, holder, 2 if is_refused else 3)


def stopped(life: Life) -> list[str]:
    """The tasks Claude Code was asked to stop, in order."""
    return [request["task_id"] for request in life.claude.requests if request["subtype"] == "stop_task"]


def sent[F](holder: Holder, kind: type[F]) -> list[F]:
    return [frame for frame in holder.read if isinstance(frame, kind)]


async def end_of[T](task: asyncio.Task[T]) -> T:
    async with asyncio.timeout(DEADLINE_SECONDS):
        return await task
