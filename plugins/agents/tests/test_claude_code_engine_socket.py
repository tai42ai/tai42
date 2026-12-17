"""The daemon's socket: one connection at a time, what each frame of it reaches, and its ends."""

from __future__ import annotations

import asyncio
import logging
import select
import shutil
import socket
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.codec import ProtocolFault, read_up_frame, write_down_frame
from tai42_agents.claude_code.engine.delivery import Acknowledged, Delivery, SpillBlockedError
from tai42_agents.claude_code.engine.engine_socket import EngineSocket
from tai42_agents.claude_code.engine.protocol import (
    AckFrame,
    AttachFrame,
    DownFrame,
    EngineEvent,
    EventFrame,
    FailFrame,
    FatalFrame,
    HelloFrame,
    InterruptFrame,
    KeptDownFrame,
    TakenFrame,
    UpFrame,
)

from ._engine_home import ENGINE_ID, SDK_VERSION, start_frame
from ._waits import DEADLINE_SECONDS, until

ATTACH = AttachFrame(acknowledged=None, turn=None, asks=[], held=[])
HELLO = HelloFrame(engine_id=ENGINE_ID, sdk_version=SDK_VERSION, state="idle", unanswered=[])


class Engine:
    """The delivery, and a handler that takes each frame at once and records what it is handed."""

    def __init__(self, *, close_timeout_seconds: float = DEADLINE_SECONDS) -> None:
        self.turn: int | None = None
        self.answered: list[Acknowledged] = []
        self.took: list[KeptDownFrame] = []
        self.failure: Exception | None = None
        self.delivery = Delivery(engine_id=ENGINE_ID, max_body_bytes=262144, workspace=Path())
        self.socket = EngineSocket(
            Path(),
            engine_id=ENGINE_ID,
            sdk_version=SDK_VERSION,
            delivery=self.delivery,
            handler=self,
            close_timeout_seconds=close_timeout_seconds,
        )

    def open_turn(self) -> int | None:
        return self.turn

    def acknowledged(self, acknowledged: Acknowledged) -> None:
        self.answered.append(acknowledged)

    def take(self, frame: KeptDownFrame) -> None:
        if self.failure is not None:
            raise self.failure
        self.took.append(frame)
        self.delivery.reply(TakenFrame(id=frame.id))

    def send(self, text: str = "hi") -> EventFrame:
        return self.delivery.send(
            lambda seq: EventFrame(seq=seq, turn=1, event=EngineEvent(name="message", data={"text": text}))
        )


class Relay:
    """One connection, as a relay of the holder's makes it."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self.writer = writer

    @classmethod
    async def join(cls, *frames: DownFrame) -> Relay:
        relay = cls(*await asyncio.open_unix_connection("engine.sock"))
        relay.send(*frames)
        return relay

    def send(self, *frames: DownFrame) -> None:
        self.writer.write(b"".join(write_down_frame(frame) for frame in frames))

    async def read(self) -> UpFrame | None:
        async def fetch(path: str) -> bytes:
            raise AssertionError(f"read {path}")

        return await read_up_frame(self._reader, max_body_bytes=262144, fetch=fetch)


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A socket's path is bounded by the kernel: it is named from the home, as the engine names it.
    monkeypatch.chdir(tmp_path)


def run(scenario: Callable[[Engine], Awaitable[None]], *, close_timeout_seconds: float = DEADLINE_SECONDS) -> None:
    """Play ``scenario`` against a listening socket, and close it."""

    async def play() -> None:
        engine = Engine(close_timeout_seconds=close_timeout_seconds)
        await engine.socket.listen()
        await scenario(engine)
        await engine.socket.close()

    asyncio.run(asyncio.wait_for(play(), DEADLINE_SECONDS))


def test_an_attach_is_answered_with_hello_the_kept_frames_and_every_later_one() -> None:
    async def scenario(engine: Engine) -> None:
        logged, kept = engine.send(), engine.send()
        relay = await Relay.join(AttachFrame(acknowledged=f"{ENGINE_ID}/1", turn=None, asks=[], held=[]))

        assert await relay.read() == HELLO
        assert await relay.read() == kept
        assert engine.answered == [Acknowledged(frame=logged, by=AckFrame(seq=1))]
        later = engine.send()
        assert await relay.read() == later

    run(scenario)


def test_hello_names_the_turn_that_is_open() -> None:
    async def scenario(engine: Engine) -> None:
        engine.turn = 4
        relay = await Relay.join(ATTACH)

        assert await relay.read() == HelloFrame(
            engine_id=ENGINE_ID, sdk_version=SDK_VERSION, state="mid_turn", turn=4, unanswered=[]
        )

    run(scenario)


def test_hello_names_the_held_frame_whose_answer_was_not_read() -> None:
    async def scenario(engine: Engine) -> None:
        engine.send()
        relay = await Relay.join(AttachFrame(acknowledged=None, turn=None, asks=[], held=[f"{ENGINE_ID}/1"]))

        hello = await relay.read()
        assert isinstance(hello, HelloFrame)
        assert hello.unanswered == [f"{ENGINE_ID}/1"]

    run(scenario)


def test_the_handler_is_handed_each_new_frame_and_each_answer_once() -> None:
    async def scenario(engine: Engine) -> None:
        failed = engine.delivery.send(lambda seq: FailFrame(seq=seq, code="resume_failed", message="gone"))
        interrupt = InterruptFrame(id="d-1", turn=1)
        relay = await Relay.join(ATTACH, AckFrame(seq=1), AckFrame(seq=1), interrupt, interrupt)

        assert [await relay.read() for _ in range(4)] == [HELLO, failed, TakenFrame(id="d-1"), TakenFrame(id="d-1")]
        assert engine.answered == [Acknowledged(frame=failed, by=AckFrame(seq=1))]
        assert engine.took == [interrupt]

    run(scenario)


@pytest.mark.parametrize("first_attaches", [True, False])
def test_a_second_connection_ends_the_first_and_is_presented_what_it_did_not_acknowledge(first_attaches: bool) -> None:
    async def scenario(engine: Engine) -> None:
        kept = engine.send()
        first = await Relay.join(*([ATTACH] if first_attaches else []))
        if first_attaches:
            assert [await first.read(), await first.read()] == [HELLO, kept]

        second = await Relay.join(ATTACH)

        assert await first.read() is None
        assert [await second.read(), await second.read()] == [HELLO, kept]
        later = engine.send()
        assert await second.read() == later

    run(scenario)


@pytest.mark.parametrize("sent", [[], [ATTACH]])
def test_a_connections_end_ends_nothing_of_the_engine(sent: list[DownFrame]) -> None:
    async def scenario(engine: Engine) -> None:
        first = await Relay.join(*sent)
        if sent:
            assert await first.read() == HELLO
        first.writer.write_eof()
        assert await first.read() is None

        kept = engine.send()
        second = await Relay.join(ATTACH)
        assert [await second.read(), await second.read()] == [HELLO, kept]
        assert not engine.socket.fault.done()

    run(scenario)


def test_a_relay_that_was_killed_is_a_connections_end() -> None:
    async def scenario(engine: Engine) -> None:
        # Ended with its hello unread, the connection is reset and not closed.
        with _join_and_read_nothing() as peer:
            await until(lambda: select.select([peer], [], [], 0)[0])
        kept = [engine.send() for _ in range(3)]
        await until(lambda: engine.socket._connection is None)

        second = await Relay.join(ATTACH)
        assert [await second.read() for _ in range(4)] == [HELLO, *kept]
        assert not engine.socket.fault.done()

    run(scenario)


@pytest.mark.parametrize(
    ("sent", "fault"),
    [
        ([AckFrame(seq=1)], "a connection's first frame is ack, not attach"),
        ([ATTACH, ATTACH], "attach inside a connection"),
        ([ATTACH, start_frame()], "start inside a connection"),
    ],
)
def test_a_frame_out_of_its_place_is_a_fault(sent: list[DownFrame], fault: str) -> None:
    async def scenario(engine: Engine) -> None:
        await Relay.join(*sent)

        with pytest.raises(ProtocolFault) as raised:
            await engine.socket.fault
        assert str(raised.value) == f"{fault}: {write_down_frame(sent[-1]).decode()}"

    run(scenario)


def test_what_the_handler_raises_is_the_fault_and_a_fatal_reaches_the_connection_it_came_by() -> None:
    async def scenario(engine: Engine) -> None:
        engine.failure = ValueError("no such turn")
        relay = await Relay.join(ATTACH, InterruptFrame(id="d-1", turn=9))

        with pytest.raises(ValueError, match=r"^no such turn$"):
            await engine.socket.fault
        await engine.socket.close(FatalFrame(message="the end"))

        assert [await relay.read() for _ in range(3)] == [HELLO, FatalFrame(message="the end"), None]

    run(scenario)


def test_a_kept_frame_that_cannot_be_presented_is_a_fault() -> None:
    async def scenario(engine: Engine) -> None:
        engine.send("x" * 300000)
        shutil.rmtree(".outbox")
        Path(".outbox").write_text("in the way")
        relay = await Relay.join(ATTACH)

        with pytest.raises(SpillBlockedError):
            await engine.socket.fault
        await engine.socket.close(FatalFrame(message="the end"))
        assert [await relay.read() for _ in range(3)] == [HELLO, FatalFrame(message="the end"), None]

    run(scenario)


def test_the_first_fault_stands_where_a_later_connection_has_one_too() -> None:
    async def scenario(engine: Engine) -> None:
        await Relay.join(AckFrame(seq=1))
        await asyncio.wait({engine.socket.fault})
        second = await Relay.join(AckFrame(seq=2))
        second.writer.write_eof()
        for _ in range(20):
            await asyncio.sleep(0.01)

        with pytest.raises(ProtocolFault, match='"seq":1'):
            await engine.socket.fault

    run(scenario)


def test_a_closed_socket_accepts_no_connection_and_leaves_no_file() -> None:
    async def scenario(engine: Engine) -> None:
        await engine.socket.close(FatalFrame(message="read by nobody"))

        with pytest.raises(FileNotFoundError):
            await Relay.join()

    run(scenario)


def test_close_before_listen_has_nothing_to_close() -> None:
    async def play() -> None:
        await Engine().socket.close()

    asyncio.run(play())


def test_close_waits_for_the_frames_in_flight_to_be_read() -> None:
    async def scenario(engine: Engine) -> None:
        relay = await Relay.join(ATTACH)
        assert await relay.read() == HELLO
        sent = [engine.send("x" * 200000) for _ in range(10)]
        closing = asyncio.create_task(engine.socket.close(FatalFrame(message="the end")))

        assert [await relay.read() for _ in range(11)] == [*sent, FatalFrame(message="the end")]
        await closing

    run(scenario)


def _join_and_read_nothing() -> socket.socket:
    peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    peer.connect("engine.sock")
    peer.sendall(write_down_frame(ATTACH))
    return peer


async def _fill(engine: Engine, peer: socket.socket) -> None:
    """Have more written to ``peer`` than its socket holds, its ``hello`` first."""
    peer.setblocking(False)
    await asyncio.get_running_loop().sock_recv(peer, 1)
    for _ in range(10):
        engine.send("x" * 200000)


def test_close_gives_up_on_a_relay_that_does_not_read(caplog: pytest.LogCaptureFixture) -> None:
    async def scenario(engine: Engine) -> None:
        with _join_and_read_nothing() as peer:
            await _fill(engine, peer)
            await engine.socket.close()

    with caplog.at_level(logging.WARNING):
        run(scenario, close_timeout_seconds=0.05)

    assert [record.getMessage() for record in caplog.records] == ["the relay did not read the engine's last frames"]


def test_close_ends_where_the_relay_goes_before_it_read_the_last_frames() -> None:
    async def scenario(engine: Engine) -> None:
        peer = _join_and_read_nothing()
        await _fill(engine, peer)
        closing = asyncio.create_task(engine.socket.close())
        await asyncio.sleep(0.05)
        assert not closing.done()

        peer.close()

        await closing

    run(scenario)
