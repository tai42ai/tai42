"""The engine whole: one life between its holder's frames and its Claude Code, and its commands as processes."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import socket
import struct
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, __version__

from tai42_agents.claude_code.engine import composition, tai_engine
from tai42_agents.claude_code.engine.codec import read_up_frame, write_down_frame
from tai42_agents.claude_code.engine.engine_socket import EngineSocket
from tai42_agents.claude_code.engine.life import StartRefused, live
from tai42_agents.claude_code.engine.protocol import (
    AckFrame,
    AnswerFrame,
    AskFrame,
    AskRaisedFrame,
    AttachFrame,
    CredentialsFrame,
    DownFrame,
    EngineTurnFrame,
    EventFrame,
    FailFrame,
    FatalFrame,
    FiguresFrame,
    HelloFrame,
    InterruptFrame,
    OpenTurn,
    RewindFrame,
    SettingSignin,
    ShutdownFrame,
    ShutdownResultFrame,
    StartFrame,
    TakenFrame,
    TurnDoneFrame,
    TurnOpenedFrame,
    UpFrame,
)

from . import _claude_sdk_frames as frames
from ._asynchronous import asynchronous, let_pass
from ._claude_sdk_fake import Connected, Disconnected, Queried, ScriptedClaude
from ._claude_turn_engine import turn_frame
from ._engine_home import DEADLINE_SECONDS, ENGINE_ID, SDK_VERSION, EngineHome, ended, start_frame, wait_until

ATTACH = AttachFrame(acknowledged=None, turn=None, asks=[])
IDLE = HelloFrame(engine_id=ENGINE_ID, sdk_version=SDK_VERSION, state="idle")
PEER = {"kind": "peer", "name": "main"}
CANCELLED = {"still_queued": [], "cancelled": []}


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A socket's path is bounded by the kernel: it is named from the home, as the engine names it.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))


def credentials(id_: str, **options: Any) -> CredentialsFrame:
    return CredentialsFrame(id=id_, signin=SettingSignin(setting="A_KEY"), secret=[], options=options)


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
        async with asyncio.timeout(DEADLINE_SECONDS):
            while len(found := [frame for frame in self.read if isinstance(frame, kind)]) < count:
                assert not self.reading.done(), f"the connection ended after {self.read}"
                await asyncio.sleep(0.001)
        return found[count - 1]

    async def taken(self, *ids: str) -> None:
        async with asyncio.timeout(DEADLINE_SECONDS):
            while not set(ids) <= self.taken_ids():
                assert not self.reading.done(), f"the connection ended after {self.read}"
                await asyncio.sleep(0.001)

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

    def __init__(self, make_client: Callable[[ScriptedClaude, ClaudeAgentOptions], ClaudeSDKClient] | None) -> None:
        self.claude = ScriptedClaude()
        self.clients: list[ClaudeSDKClient] = []
        self._make_client = make_client or ScriptedClaude.client
        frame = start_frame()
        self.engine = composition.Engine(
            frame,
            engine_id=ENGINE_ID,
            engine_home=Path(),
            workspace=Path.cwd(),
            make_client=self._client,
            redact_owed=lambda: None,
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
        async with asyncio.timeout(DEADLINE_SECONDS):
            while len(self.claude.requests) < count:
                await asyncio.sleep(0.001)

    async def acted(self) -> None:
        """Wait until nothing the engine runs on a frame goes on."""
        async with asyncio.timeout(DEADLINE_SECONDS):
            while self.engine._acts:
                await asyncio.sleep(0.001)

    def disconnects(self) -> int:
        return sum(isinstance(act, Disconnected) for act in self.claude.acts)


@asynccontextmanager
async def a_life(
    make_client: Callable[[ScriptedClaude, ClaudeAgentOptions], ClaudeSDKClient] | None = None,
) -> AsyncIterator[tuple[Life, Holder]]:
    """An engine life with its holder attached and credentials placed, ended with the test."""
    life = Life(make_client)
    await life.listening.wait()
    holder = await Holder.join(ATTACH, credentials("c-1", model="one"))
    try:
        await holder.taken("c-1")
        yield life, holder
    finally:
        holder.close()
        life.running.cancel()
        # What ended the life is asserted where a test expects an end.
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await life.running


# --- A turn ---------------------------------------------------------------------------------


@asynchronous
async def test_a_turn_runs_on_a_claude_code_started_with_what_was_placed(capsys: pytest.CaptureFixture[str]) -> None:
    Path("creds").mkdir()
    Path("creds/A_TOKEN").write_text("a-value")
    async with a_life() as (life, holder):
        assert holder.read[0] == IDLE
        assert life.claude.acts == []
        turn = turn_frame(1, "hello")
        holder.send(turn)
        uuid = await life.next_message()
        options = (await life.claude.next(Connected)).options
        assert options.model == "one"
        assert options.cwd == Path.cwd()
        assert options.env["A_TOKEN"] == "a-value"
        assert options.env["HOME"] == str(Path.cwd())
        assert str(options.cli_path).endswith("claude_agent_sdk/_bundled/claude")
        assert options.resume is None
        life.claude.write_stderr("a line of its own")
        assert capsys.readouterr().err == "a line of its own\n"
        life.claude.play(
            frames.text_delta("hi"),
            frames.task_started("k", run_id="r", tool_use_id="t"),
            frames.result(uuid, text="hi there"),
        )
        assert await holder.next(TurnDoneFrame) == TurnDoneFrame(seq=4, turn=1)
        assert holder.events() == [(1, "message.delta", "hi"), (1, "message.final", "hi there")]
        assert turn.id in holder.taken_ids()


@asynchronous
async def test_the_next_turn_runs_on_the_same_claude_code() -> None:
    async with a_life() as (life, holder):
        for number in (1, 2):
            holder.send(turn_frame(number))
            life.claude.play(frames.result(await life.next_message()))
            await holder.next(TurnDoneFrame, number)
        assert len(life.clients) == 1


@asynchronous
async def test_an_interrupt_stops_the_turn_and_is_taken() -> None:
    async with a_life() as (life, holder):
        life.claude.answer("interrupt", CANCELLED)
        holder.send(turn_frame(1))
        uuid = await life.next_message()
        holder.send(InterruptFrame(id="stop", turn=1))
        await holder.taken("stop")
        await life.requested()
        life.claude.play(frames.interrupted_result(uuid))
        assert (await holder.next(TurnDoneFrame)).turn == 1


@asynchronous
async def test_a_turn_sent_again_on_another_relay_runs_once_and_hello_names_it() -> None:
    async with a_life() as (life, holder):
        turn = turn_frame(1)
        holder.send(turn)
        uuid = await life.next_message()
        holder.close()
        again = await Holder.join(ATTACH, turn)
        await again.taken(turn.id)
        assert again.read[0] == HelloFrame(engine_id=ENGINE_ID, sdk_version=SDK_VERSION, state="mid_turn", turn=1)
        life.claude.play(frames.result(uuid))
        await again.next(TurnDoneFrame)
        assert sum(isinstance(act, Queried) for act in life.claude.acts) == 1
        again.close()


@asynchronous
async def test_a_turn_runs_for_the_seconds_the_start_gives_it() -> None:
    async with a_life() as (life, holder):
        life.claude.answer("interrupt", CANCELLED)
        holder.send(turn_frame(1))
        await life.next_message()
        let_pass(start_frame().turn_timeout_seconds - 60)
        holder.send(credentials("c-2", model="one"))
        await holder.taken("c-2")
        assert life.claude.requests == []
        let_pass(60)
        assert (await holder.next(EventFrame)).event.data["code"] == "turn_timeout"


@asynchronous
async def test_a_turn_may_wait_on_a_question_for_longer_than_it_runs() -> None:
    async with a_life() as (life, holder):
        life.claude.answer("interrupt", CANCELLED)
        holder.send(turn_frame(1))
        await life.next_message()
        asking = asyncio.create_task(life.engine._asks.ask(ask))
        asked = await holder.next(AskFrame)
        let_pass(2 * start_frame().turn_timeout_seconds)
        holder.send(credentials("c-2", model="one"))
        await holder.taken("c-2")
        assert holder.events() == []
        holder.send(AskRaisedFrame(seq=asked.seq, ask_id="ask-1"), answer("a-1"))
        await asking
        let_pass(start_frame().turn_timeout_seconds)
        assert (await holder.next(EventFrame)).event.data["code"] == "turn_timeout"


@asynchronous
async def test_a_payload_past_the_bound_the_start_gives_is_spilled() -> None:
    async with a_life() as (life, holder):
        holder.send(turn_frame(1))
        await life.next_message()
        bound = start_frame().frame_max_bytes
        life.claude.play(frames.text_delta("a" * (bound // 2)), frames.text_delta("b" * bound))
        await holder.next(EventFrame, 2)
        assert holder.events() == [
            (1, "message.delta", "a" * (bound // 2)),
            (1, "message.delta", "b" * bound),
        ]
        assert holder.spilled == [".outbox/1/frames/2"]


# --- A turn of the engine's own -------------------------------------------------------------


async def a_first_turn(life: Life, holder: Holder) -> None:
    """Have a Claude Code connected, by a turn that ended."""
    holder.send(turn_frame(1))
    life.claude.play(frames.result(await life.next_message()))
    await holder.next(TurnDoneFrame)


@asynchronous
async def test_a_turn_the_engine_began_runs_under_the_number_it_is_given() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        life.claude.play(frames.echo("e", "go", origin=PEER), frames.text_delta("a"))
        asked = await holder.next(EngineTurnFrame)
        holder.send(TurnOpenedFrame(seq=asked.seq, turn=2))
        life.claude.play(frames.result(origin=PEER))
        assert (await holder.next(TurnDoneFrame, 2)).origin_kind == "peer"
        assert holder.events()[-2:] == [(2, "message.delta", "a"), (2, "message.final", "done")]


@asynchronous
async def test_hello_names_the_engines_turn_the_attach_has_just_numbered() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        life.claude.play(frames.text_delta("a"))
        asked = await holder.next(EngineTurnFrame)
        holder.close()
        opened = OpenTurn(turn=2, frame_id=f"{ENGINE_ID}/{asked.seq}")
        again = await Holder.join(AttachFrame(acknowledged=None, turn=opened, asks=[]))
        hello = await again.next(HelloFrame)
        assert (hello.state, hello.turn) == ("mid_turn", 2)
        life.claude.play(frames.result())
        assert (await again.next(TurnDoneFrame)).turn == 2
        again.close()


@asynchronous
async def test_a_refused_engine_turn_is_interrupted_and_its_task_started_for_nothing() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        life.claude.answer("interrupt", CANCELLED)
        life.claude.play(frames.text_delta("a"), frames.task_started("k", run_id="r", tool_use_id="t"))
        asked = await holder.next(EngineTurnFrame)
        holder.send(TurnOpenedFrame(seq=asked.seq, error="turn 1 ran since the event"))
        await life.requested()
        life.claude.play(frames.interrupted_result(), frames.text_delta("next"))
        await holder.next(EngineTurnFrame, 2)
        assert not any(turn == 2 for turn, _, _ in holder.events())


# --- A question -----------------------------------------------------------------------------


def ask(seq: int) -> AskFrame:
    return AskFrame(seq=seq, turn=1, question="Go on?", answer_format="text")


def answer(id_: str, ask_id: str = "ask-1") -> AnswerFrame:
    return AnswerFrame(id=id_, ask_id=ask_id, outcome="answered", answer="yes")


@asynchronous
async def test_a_question_gets_the_answer_of_the_id_it_was_raised_under() -> None:
    async with a_life() as (life, holder):
        asking = asyncio.create_task(life.engine._asks.ask(ask))
        asked = await holder.next(AskFrame)
        holder.send(AskRaisedFrame(seq=asked.seq, ask_id="ask-1"), answer("a-1"), answer("a-2"))
        assert await asking == answer("a-1")
        await holder.taken("a-1", "a-2")
        assert not any(isinstance(frame, FailFrame) for frame in holder.read)


@asynchronous
async def test_an_answer_to_no_question_is_the_running_turns_error() -> None:
    async with a_life() as (life, holder):
        holder.send(turn_frame(1))
        uuid = await life.next_message()
        holder.send(answer("a-1"))
        await holder.taken("a-1")
        life.claude.play(frames.result(uuid))
        await holder.next(TurnDoneFrame)
        assert holder.events()[0] == (1, "error", "the engine holds no question ask-1")


@asynchronous
async def test_an_answer_to_no_question_read_with_the_turns_frame_is_that_turns_error() -> None:
    async with a_life() as (life, holder):
        holder.send(turn_frame(1), answer("a-1"))
        life.claude.play(frames.result(await life.next_message()))
        await holder.next(TurnDoneFrame)
        assert holder.events() == [
            (1, "error", "the engine holds no question ask-1"),
            (1, "message.final", "done"),
        ]
        assert not any(isinstance(frame, FailFrame) for frame in holder.read)


@asynchronous
async def test_an_answer_to_no_question_behind_the_turns_end_fails_the_session() -> None:
    async with a_life() as (life, holder):
        holder.is_acknowledging = False
        await a_first_turn(life, holder)
        holder.send(answer("a-1"))
        assert (await holder.next(FailFrame)).code == "unknown_ask"


@asynchronous
async def test_an_answer_to_no_question_outside_a_turn_fails_the_session() -> None:
    async with a_life() as (_, holder):
        holder.send(answer("a-1"))
        failed = await holder.next(FailFrame)
        assert failed == FailFrame(seq=1, code="unknown_ask", message="the engine holds no question ask-1")
        await holder.taken("a-1")


# --- A restart on new credentials -----------------------------------------------------------


@asynchronous
async def test_new_credentials_restart_an_idle_claude_code_and_the_same_ones_do_not() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        holder.send(credentials("c-2", model="one"))
        await holder.taken("c-2")
        holder.send(credentials("c-3", model="two"))
        await life.claude.next(Disconnected)
        await life.claude.next(Connected)
        assert (await life.claude.next(Connected)).options.model == "two"
        holder.send(turn_frame(2))
        life.claude.play(frames.result(await life.next_message()))
        await holder.next(TurnDoneFrame, 2)
        assert len(life.clients) == 2


@asynchronous
async def test_credentials_placed_in_a_turn_restart_claude_code_at_its_end() -> None:
    async with a_life() as (life, holder):
        holder.send(turn_frame(1))
        uuid = await life.next_message()
        holder.send(credentials("c-2", model="two"))
        await holder.taken("c-2")
        assert life.disconnects() == 0
        life.claude.play(frames.state_changed("running"), frames.result(uuid))
        await holder.next(TurnDoneFrame)
        assert life.disconnects() == 0
        life.claude.play(frames.state_changed("idle"))
        await life.claude.next(Connected)
        assert (await life.claude.next(Connected)).options.model == "two"


@asynchronous
async def test_a_restart_ends_the_interrupt_claude_code_had_not_answered() -> None:
    async with a_life() as (life, holder):
        life.claude.hold("interrupt")
        holder.send(turn_frame(1))
        uuid = await life.next_message()
        holder.send(credentials("c-2", model="two"), InterruptFrame(id="stop", turn=1))
        await life.requested()
        life.claude.play(frames.result(uuid), frames.state_changed("idle"))
        for _ in range(2):
            await life.claude.next(Connected)
        # The SDK's own limit on the answer to a request.
        let_pass(60)
        await life.acted()
        holder.send(turn_frame(2))
        life.claude.play(frames.result(await life.next_message()))
        await holder.next(TurnDoneFrame, 2)


# --- A turn Claude Code ended on an error ---------------------------------------------------


@asynchronous
async def test_a_turns_error_carries_the_logs_last_lines() -> None:
    async with a_life() as (life, holder):
        holder.send(turn_frame(1))
        uuid = await life.next_message()
        Path("engine.log").write_text("one\ntwo\nthree\nclaude: warning: the proxy refused the connection\n")
        life.claude.play(frames.error_result(uuid, subtype="error_during_execution", errors=["it stopped"]))
        await holder.next(TurnDoneFrame)
        text = "it stopped\ntwo\nthree\nclaude: warning: the proxy refused the connection"
        assert holder.events() == [(1, "error", text)]


# --- A failure ------------------------------------------------------------------------------


async def _fatal_of(holder: Holder) -> str:
    last = await holder.to_the_end()
    assert isinstance(last, FatalFrame)
    return last.message


@asynchronous
async def test_a_connect_that_fails_is_the_engines_end() -> None:
    async with a_life() as (life, holder):
        life.claude.refuse_connect(OSError("no space left"))
        holder.send(turn_frame(1))
        assert await _fatal_of(holder) == "OSError: no space left"
        with pytest.raises(OSError, match=r"^no space left$"):
            await life.running


@asynchronous
async def test_a_claude_code_that_dies_is_the_engines_end_and_is_disconnected() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        life.claude.die(3)
        assert (await _fatal_of(holder)).startswith("ProcessError: Command failed with exit code 3")
        assert life.disconnects() == 1


@asynchronous
async def test_a_claude_code_that_ends_with_no_error_is_the_engines_end_too() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        life.claude.die(0)
        assert await _fatal_of(holder) == "RuntimeError: Claude Code ended by itself"


@asynchronous
async def test_a_frame_the_engine_has_no_act_for_is_its_end() -> None:
    async with a_life() as (_, holder):
        holder.send(RewindFrame(id="r-1", turn=1))
        assert await _fatal_of(holder) == "RuntimeError: the engine does not act on a RewindFrame"


@asynchronous
async def test_credentials_that_name_an_absent_file_are_its_end_and_are_not_taken() -> None:
    async with a_life() as (_, holder):
        holder.send(CredentialsFrame(id="c-2", signin=SettingSignin(setting="A"), secret=["A"], options={}))
        assert (await _fatal_of(holder)).startswith(
            "ProtocolFault: the credentials frame names secrets that have no file: A"
        )
        assert holder.taken_ids() == {"c-1"}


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
    return _StuckClient(claude.client(options))


@asynchronous
async def test_what_fails_after_the_failure_goes_to_the_log(caplog: pytest.LogCaptureFixture) -> None:
    async with a_life(stuck) as (life, holder):
        await a_first_turn(life, holder)
        life.claude.die(3)
        assert (await _fatal_of(holder)).startswith("ProcessError: ")
        assert "the end of Claude Code failed too" in caplog.text
        assert "OSError: it does not end" in caplog.text


@asynchronous
async def test_a_second_failure_goes_to_the_log(caplog: pytest.LogCaptureFixture) -> None:
    async with a_life() as (life, holder):
        life.claude.hold("interrupt")
        holder.send(turn_frame(1))
        await life.next_message()
        holder.send(InterruptFrame(id="stop", turn=1))
        await life.requested()
        life.claude.die(3)
        assert "exit code 3" in await _fatal_of(holder)
        assert "a further failure of the engine's" in caplog.text


# --- The shutdown ---------------------------------------------------------------------------


@asynchronous
async def test_a_shutdown_ends_claude_code_and_the_turn_and_removes_the_credentials() -> None:
    Path("creds").mkdir()
    Path("creds/A_TOKEN").write_text("a-value")
    async with a_life() as (life, holder):
        holder.send(turn_frame(1))
        await life.next_message()
        life.claude.play(frames.text_delta("half"))
        await holder.next(EventFrame)
        holder.send(ShutdownFrame(id="end"))
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
        assert [frame.turn for frame in holder.read if isinstance(frame, TurnDoneFrame)] == [1]
        assert life.disconnects() == 1
        assert not Path("creds").exists()
        await life.running


@asynchronous
async def test_a_shutdown_read_with_the_turn_before_it_ends_that_turn_too() -> None:
    async with a_life() as (life, holder):
        turn = turn_frame(1)
        holder.send(turn, ShutdownFrame(id="end"))
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
        assert [frame.turn for frame in holder.read if isinstance(frame, TurnDoneFrame)] == [1]
        assert turn.id in holder.taken_ids()
        assert not any(isinstance(act, Queried) for act in life.claude.acts)
        await life.running


@asynchronous
async def test_a_shutdown_does_not_wait_for_an_interrupt_claude_code_leaves_unanswered() -> None:
    async with a_life() as (life, holder):
        life.claude.hold("interrupt")
        holder.send(turn_frame(1))
        await life.next_message()
        holder.send(InterruptFrame(id="stop", turn=1), ShutdownFrame(id="end"))
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
        await life.running


class _SlowToLeave:
    """A client whose process, stopped as it starts, takes until ``may_leave`` to end."""

    def __init__(self) -> None:
        self.is_starting = asyncio.Event()
        self.may_leave = asyncio.Event()

    async def connect(self) -> None:
        self.is_starting.set()
        try:
            await asyncio.Event().wait()
        finally:
            await self.may_leave.wait()


@asynchronous
async def test_a_shutdown_waits_for_the_claude_code_a_stopped_turn_was_starting() -> None:
    client: Any = _SlowToLeave()
    async with a_life(lambda claude, options: client) as (life, holder):
        holder.send(turn_frame(1))
        await client.is_starting.wait()
        holder.send(InterruptFrame(id="stop", turn=1))
        await holder.next(TurnDoneFrame)
        holder.send(ShutdownFrame(id="end"), credentials("c-2", model="one"))
        await holder.taken("c-2")
        for _ in range(20):
            await asyncio.sleep(0)
        assert not any(isinstance(frame, ShutdownResultFrame) for frame in holder.read)
        client.may_leave.set()
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
        await life.running


@asynchronous
async def test_a_shutdown_waits_for_the_end_of_what_the_engine_ran() -> None:
    may_end = asyncio.Event()

    async def act() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            await may_end.wait()

    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        life.engine._begin(act())
        holder.send(ShutdownFrame(id="end"))
        async with asyncio.timeout(DEADLINE_SECONDS):
            while not life.engine._is_ending:
                await asyncio.sleep(0.001)
        for _ in range(20):
            await asyncio.sleep(0)
        assert life.disconnects() == 0
        may_end.set()
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)


async def _shut_down_at_the_question_after_the_result(life: Life, holder: Holder) -> list[UpFrame]:
    """Shut down while Claude Code has not said where its servers stand; the frames since the result."""
    await life.requested()
    read = len(holder.read)
    holder.send(ShutdownFrame(id="end"))
    assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
    return holder.read[read:-1]


@asynchronous
async def test_a_shutdown_behind_a_turns_result_sends_its_figures() -> None:
    async with a_life() as (life, holder):
        life.claude.hold("mcp_status")
        holder.send(turn_frame(1))
        uuid = await life.next_message()
        life.claude.play(frames.init({"name": "a", "status": "pending"}), frames.result(uuid, total_cost_usd=3))
        assert (await holder.next(EventFrame)).event.name == "message.final"
        assert await _shut_down_at_the_question_after_the_result(life, holder) == [
            FiguresFrame(seq=2, turn=1, input_tokens=5, output_tokens=2, cost_usd=3),
            TurnDoneFrame(seq=3, turn=1),
        ]


@asynchronous
async def test_a_shutdown_behind_the_result_of_the_engines_own_turn_sends_its_figures_and_its_origin() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        life.claude.hold("mcp_status")
        life.claude.play(frames.init({"name": "a", "status": "pending"}), frames.echo("e", "go", origin=PEER))
        asked = await holder.next(EngineTurnFrame)
        holder.send(TurnOpenedFrame(seq=asked.seq, turn=2))
        life.claude.play(frames.result(origin=PEER, total_cost_usd=2.50012))
        await holder.next(EventFrame, 2)
        assert await _shut_down_at_the_question_after_the_result(life, holder) == [
            FiguresFrame(seq=6, turn=2, input_tokens=5, output_tokens=2, cost_usd=2.5),
            TurnDoneFrame(seq=7, turn=2, origin_kind="peer"),
        ]


@asynchronous
async def test_a_frame_read_while_the_engine_ends_is_taken_and_begins_nothing() -> None:
    async with a_life() as (life, holder):
        holder.is_acknowledging = False
        holder.send(turn_frame(1))
        await life.next_message()
        holder.send(ShutdownFrame(id="end"))
        done = await holder.next(TurnDoneFrame)
        turn = turn_frame(2)
        holder.send(InterruptFrame(id="stop", turn=1), credentials("c-2", model="two"), turn)
        await holder.taken("stop", "c-2", turn.id)
        assert not life.engine._acts
        holder.send(AckFrame(seq=done.seq))
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
        assert len(life.clients) == 1
        await life.running


@asynchronous
async def test_a_disconnect_that_fails_at_the_shutdown_is_the_engines_end() -> None:
    async with a_life(stuck) as (life, holder):
        await a_first_turn(life, holder)
        holder.send(ShutdownFrame(id="end"))
        assert await _fatal_of(holder) == "OSError: it does not end"
        with pytest.raises(OSError, match=r"^it does not end$"):
            await life.running


# --- The commands, as the session runs them -------------------------------------------------


@pytest.fixture
def home(tmp_path: Path) -> Iterator[EngineHome]:
    home = EngineHome(tmp_path, entry="engine.tai_engine")
    yield home
    home.end()


def start(home: EngineHome) -> None:
    assert home.start() == (0, "")
    # The socket's peer is the process that listens: the daemon, which the home ends with the test.
    with socket.socket(socket.AF_UNIX) as peer:
        peer.connect("engine.sock")
        pid, _, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    (home.path / "pids").write_text(f"{pid}\n")


def shut_down(home: EngineHome) -> str:
    """Shut the daemon down over a relay, and return what the relay wrote."""
    stdin = b"".join(write_down_frame(frame) for frame in (ATTACH, credentials("c-1"), ShutdownFrame(id="end")))
    relay = home.run("attach")
    assert relay.stdin is not None
    relay.stdin.write(stdin)
    relay.stdin.flush()
    assert relay.stdout is not None
    output = relay.stdout.read().decode()

    assert relay.wait(DEADLINE_SECONDS) == 0
    wait_until(home.lock_is_free)
    return output


def test_a_daemon_started_attached_to_and_shut_down(home: EngineHome) -> None:
    start(home)

    output = shut_down(home)

    assert '"state":"idle"' in output
    assert f'"sdk_version":"{__version__}"' in output
    assert '"shutdown_result"' in output
    assert home.log() == ""


def test_a_daemon_that_fails_says_so_and_ends(home: EngineHome) -> None:
    start(home)

    @asynchronous
    async def run() -> None:
        holder = await Holder.join(ATTACH, turn_frame(1))
        assert await _fatal_of(holder) == "RuntimeError: a turn came before any credentials frame"

    run()
    wait_until(home.lock_is_free)
    assert "RuntimeError: a turn came before any credentials frame" in home.log()


def test_a_daemon_begins_on_a_workspace_with_none_of_an_ended_ones_spills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    left = tmp_path / ".outbox/1/frames/7"
    left.parent.mkdir(parents=True)
    left.write_text("{}")
    left_at_the_start: list[bool] = []

    async def run_engine(frame: StartFrame, listening: Callable[[], None], **_: object) -> None:
        left_at_the_start.append(left.exists())

    monkeypatch.setattr(tai_engine, "_WORKSPACE", tmp_path)
    monkeypatch.setattr(composition, "run_engine", run_engine)
    tai_engine._run_daemon(start_frame(), lambda: None)
    assert left_at_the_start == [False]


def test_a_spill_an_ended_engine_left_that_cannot_be_removed_refuses_the_start_with_the_way_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    left = tmp_path / ".outbox/1/frames/7"
    left.parent.mkdir(parents=True)
    left.write_text("{}")

    def refuse(path: object, **_: object) -> None:
        raise PermissionError(errno.EACCES, "Permission denied")

    async def run_engine(frame: StartFrame, listening: Callable[[], None], **_: object) -> None:
        raise AssertionError("the engine ran")

    monkeypatch.setattr(tai_engine, "_WORKSPACE", tmp_path)
    monkeypatch.setattr(composition, "run_engine", run_engine)
    monkeypatch.setattr(os, "unlink", refuse)
    with pytest.raises(StartRefused) as raised:
        tai_engine._run_daemon(start_frame(), lambda: None)
    assert str(raised.value) == (
        "the engine cannot start until what an ended engine spilled is removed: "
        f"PermissionError: [Errno 13] Permission denied at {left}; removing that path from the workspace lets it start"
    )


def _withhold_the_sdk(home: EngineHome) -> None:
    """Have every import of the Agent SDK fail in the commands run from here on: the home comes first on their path."""
    (home.path / "claude_agent_sdk.py").write_text("raise ImportError('the Agent SDK is withheld')\n")


def test_a_relay_a_settle_and_a_start_that_joins_do_not_load_the_sdk(home: EngineHome) -> None:
    start(home)
    _withhold_the_sdk(home)

    assert home.start() == (0, "")
    assert '"shutdown_result"' in shut_down(home)
    assert ended(home.run("settle")) == (0, "")


def test_an_sdk_that_does_not_load_is_the_starts_failure(home: EngineHome) -> None:
    _withhold_the_sdk(home)
    assert home.start() == (1, "ImportError: the Agent SDK is withheld\n")


def test_settle_removes_the_credentials_an_ended_engine_left(home: EngineHome) -> None:
    (home.path / "creds").mkdir()
    (home.path / "creds" / "A_TOKEN").write_text("a-value")

    assert ended(home.run("settle")) == (0, "")
    assert not (home.path / "creds").exists()


def test_settle_says_what_it_could_not_remove(home: EngineHome) -> None:
    (home.path / "creds").write_text("no directory")

    assert ended(home.run("settle")) == (
        1,
        "credential_removal_failed NotADirectoryError: [Errno 20] Not a directory: 'creds' at creds\n",
    )


@pytest.mark.parametrize("arguments", [[], ["stop"], ["start", "now"]])
def test_another_command_is_refused_with_the_usage(arguments: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert tai_engine.main(arguments) == 2
    assert capsys.readouterr().err == "usage: python3 -m engine.tai_engine start|attach|settle\n"
