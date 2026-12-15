"""The engine's life: the start's exits, the one daemon of a home, and the daemon's end with its last frame."""

from __future__ import annotations

import asyncio
import fcntl
import os
import signal
import socket
import subprocess
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from typing import Any

import pytest

from tai42_agents.claude_code.engine import engine_log, life
from tai42_agents.claude_code.engine.codec import read_up_frame, write_down_frame
from tai42_agents.claude_code.engine.delivery import Acknowledged, Delivery
from tai42_agents.claude_code.engine.engine_socket import EngineSocket
from tai42_agents.claude_code.engine.protocol import (
    AttachFrame,
    FatalFrame,
    HelloFrame,
    KeptDownFrame,
    ShutdownFrame,
    ShutdownResultFrame,
    UpFrame,
)
from tai42_agents.claude_code.engine.shutdown import settle

from ._engine_home import DEADLINE_SECONDS, ENGINE_ID, SDK_VERSION, EngineHome, ended, kill, start_frame, wait_until
from ._fetch_nothing import fetch_nothing

ATTACH = write_down_frame(AttachFrame(acknowledged=None, turn=None, asks=[]))
HELLO = HelloFrame(engine_id=ENGINE_ID, sdk_version=SDK_VERSION, state="idle")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[EngineHome]:
    # A socket's path is bounded by the kernel: the tests name it from the home, as the engine does.
    monkeypatch.chdir(tmp_path)
    home = EngineHome(tmp_path)
    yield home
    home.end()


def converse(*sent: bytes, count: int | None = None) -> list[UpFrame]:
    """What the daemon of the working directory answers ``sent``: ``count`` frames, or all to the connection's end."""

    async def run() -> list[UpFrame]:
        reader, writer = await asyncio.open_unix_connection("engine.sock")
        writer.write(b"".join(sent))
        frames: list[UpFrame] = []
        while count is None or len(frames) < count:
            frame = await read_up_frame(reader, max_body_bytes=262144, fetch=fetch_nothing)
            if frame is None:
                break
            frames.append(frame)
        writer.close()
        return frames

    return asyncio.run(asyncio.wait_for(run(), DEADLINE_SECONDS))


# --- The start, on real processes -----------------------------------------------------------


def test_a_start_ends_once_its_daemon_listens_and_the_daemon_outlives_it(home: EngineHome) -> None:
    process = home.begin_start()
    assert ended(process) == (0, "")

    (daemon,) = home.pids()
    assert converse(ATTACH, count=1) == [HELLO]
    assert os.getsid(daemon) != os.getsid(0)
    assert not home.lock_is_free()


def test_a_step_that_fails_before_the_listen_is_the_starts_failure(home: EngineHome) -> None:
    assert home.start(raises="no home\nto live on \udc80") == (1, "RuntimeError: no home\nto live on \\udc80\n")
    wait_until(home.lock_is_free)
    assert not (home.path / "engine.sock").exists()


def test_a_step_that_refuses_the_start_has_the_whole_of_its_text(home: EngineHome) -> None:
    assert home.start(refuses="the engine cannot start on this home") == (1, "the engine cannot start on this home\n")


def test_a_daemon_that_ends_with_no_word_is_the_starts_failure(home: EngineHome) -> None:
    assert home.start(exits=True) == (1, "the engine's daemon ended before it listened\n")


def test_a_home_the_daemon_cannot_write_its_log_on_is_the_starts_failure(home: EngineHome) -> None:
    (home.path / "engine.log").mkdir()

    status, stderr = home.start()

    assert status == 1
    assert stderr == "IsADirectoryError: [Errno 21] Is a directory: 'engine.log'\n"


def test_the_files_a_start_makes_are_no_programs(home: EngineHome) -> None:
    before = os.umask(0)
    try:
        home.start()
    finally:
        os.umask(before)

    modes = {name: (home.path / name).stat().st_mode & 0o777 for name in ("engine.lock", "engine.log")}
    assert modes == {"engine.lock": 0o644, "engine.log": 0o644}


def test_a_home_that_takes_no_lock_file_is_the_starts_failure(home: EngineHome) -> None:
    (home.path / life.LOCK_NAME).symlink_to(home.path / "absent" / life.LOCK_NAME)

    assert home.start() == (1, "FileNotFoundError: [Errno 2] No such file or directory: 'engine.lock'\n")
    assert home.pids() == []


@pytest.mark.parametrize(
    ("stdin", "stderr"),
    [
        (b"", "ProtocolFault: the start's stdin holds no start frame: \n"),
        (b"99\n{", "ProtocolFault: the start's stdin holds no start frame: 99\n{\n"),
        (ATTACH, f"ProtocolFault: the start's stdin holds no start frame: {ATTACH.decode()}\n"),
        (b"start\n", "ProtocolFault: a malformed length line: start\n"),
    ],
)
def test_a_start_with_no_start_frame_starts_nothing(home: EngineHome, stdin: bytes, stderr: str) -> None:
    assert home.start(stdin) == (1, stderr)
    assert home.pids() == []


def test_a_start_on_a_home_with_a_daemon_joins_it(home: EngineHome) -> None:
    home.start()

    assert home.start() == (0, "")

    assert len(home.pids()) == 1
    assert converse(ATTACH, count=1) == [HELLO]


def test_a_start_meeting_a_daemon_still_at_its_steps_waits_for_it(home: EngineHome) -> None:
    first = home.begin_start(until="go")
    home.wait_for_pids(1)
    second = home.begin_start()
    with pytest.raises(subprocess.TimeoutExpired):
        second.wait(timeout=0.5)

    (home.path / "go").touch()

    assert ended(first) == (0, "")
    assert ended(second) == (0, "")
    assert len(home.pids()) == 1


def test_a_start_takes_over_from_a_daemon_that_dies_at_its_steps(home: EngineHome) -> None:
    first = home.begin_start(until="never")
    (dying,) = home.wait_for_pids(1)
    second = home.begin_start()

    kill(dying)

    assert ended(first) == (1, "the engine's daemon ended before it listened\n")
    assert ended(second) == (0, "")
    assert len(home.pids()) == 2
    assert converse(ATTACH, count=1) == [HELLO]


def test_a_daemon_whose_start_was_killed_goes_on_to_listen_and_the_next_start_joins_it(home: EngineHome) -> None:
    first = home.begin_start(until="go")
    home.wait_for_pids(1)
    first.kill()
    first.wait()
    (home.path / "go").touch()

    assert home.start() == (0, "")
    assert len(home.pids()) == 1
    # Ended as an engine ends, the daemon has met the start's end without a failure.
    assert converse(ATTACH, write_down_frame(ShutdownFrame(id="d-1")))[0] == HELLO
    wait_until(home.lock_is_free)
    assert home.log() == ""


def _runs(pid: int) -> bool:
    """Whether the process runs; one that ended and waits to be reaped does not."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


@pytest.mark.parametrize("child", ["ends", "stays"])
def test_a_killed_daemons_processes_end_before_its_home_is_free(home: EngineHome, child: str) -> None:
    home.start(child=child)
    daemon, left = home.pids()
    assert _runs(left)

    kill(daemon)

    wait_until(home.lock_is_free)
    assert not _runs(left)
    assert (home.path / "told").exists()
    assert home.log() == ""


def test_a_stop_sent_to_the_guard_and_the_daemon_together_frees_the_home_once_their_processes_have_ended(
    home: EngineHome,
) -> None:
    home.start(child="stays")
    daemon, left = home.pids()
    guard = int(Path(f"/proc/{daemon}/stat").read_text().rsplit(")", 1)[1].split()[1])

    os.kill(guard, signal.SIGTERM)
    os.kill(daemon, signal.SIGTERM)

    wait_until(home.lock_is_free)
    assert not _runs(left)
    assert (home.path / "told").exists()


def test_settle_after_a_daemon_was_killed_pays_once_its_processes_have_ended(home: EngineHome) -> None:
    home.start(child="stays")
    daemon, left = home.pids()
    kill(daemon)
    wait_until(lambda: not _runs(daemon))
    assert _runs(left)
    left_running_at_the_pay: list[bool] = []

    def redact_owed() -> None:
        left_running_at_the_pay.append(_runs(left))

    assert settle(home.path, redact_owed) == 0

    assert left_running_at_the_pay == [False]


def test_a_start_after_a_daemon_was_killed_starts_another_over_its_socket_file(home: EngineHome) -> None:
    home.start()
    kill(*home.pids())
    wait_until(home.lock_is_free)
    assert (home.path / "engine.sock").exists()

    assert home.start() == (0, "")
    assert converse(ATTACH, count=1) == [HELLO]


def test_a_start_says_what_a_daemon_of_another_protocol_answers_and_goes_on_once_it_ends(home: EngineHome) -> None:
    with (home.path / life.LOCK_NAME).open("w") as lock, socket.socket(socket.AF_UNIX) as other:
        fcntl.flock(lock, fcntl.LOCK_EX)
        other.bind("engine.sock")
        other.listen()
        process = home.begin_start()
        other.settimeout(DEADLINE_SECONDS)
        # One connection ended with no answer, one broken with its attach unread, then what is no frame.
        connection, _ = other.accept()
        assert connection.recv(len(ATTACH)) == ATTACH
        connection.close()
        connection, _ = other.accept()
        connection.recv(1)
        connection.close()
        connection, _ = other.accept()
        connection.recv(len(ATTACH))
        connection.sendall(b"ready\n")
        other.close()
        connection.close()

    assert ended(process) == (
        0,
        "the daemon on this home does not answer hello: a malformed length line: ready\n",
    )
    assert converse(ATTACH, count=1) == [HELLO]


def test_a_start_takes_no_spilled_answer_for_a_hello(home: EngineHome) -> None:
    async def ask() -> bool:
        body = b'{"v":2,"type":"event","spilled":{"member":"event.data","path":"p","bytes":1},"event":{"name":"n"}}'

        def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.write(b"%d\n%b" % (len(body), body))

        server = await asyncio.start_unix_server(answer, "engine.sock")
        answered = await life._daemon_answers(Path(), 262144)
        server.close()
        return answered

    assert asyncio.run(ask()) is False


def test_a_shutdowns_result_is_the_daemons_last_frame_and_its_end_frees_the_home(home: EngineHome) -> None:
    home.start()

    frames = converse(ATTACH, write_down_frame(ShutdownFrame(id="d-1")))

    assert frames == [HELLO, ShutdownResultFrame(id="d-1", ok=True)]
    wait_until(home.lock_is_free)
    assert not (home.path / "engine.sock").exists()
    assert home.log() == ""


def test_a_frame_the_daemon_cannot_read_ends_it_with_a_fatal_and_its_log_holds_the_failure(home: EngineHome) -> None:
    home.start()

    frames = converse(ATTACH, b"what\n")

    assert frames == [HELLO, FatalFrame(message="ProtocolFault: a malformed length line: what")]
    wait_until(home.lock_is_free)
    assert home.log().startswith("Traceback (most recent call last):\n")
    assert home.log().endswith("ProtocolFault: a malformed length line: what\n")
    assert home.start() == (0, "")


# --- The daemon's end, in this process ------------------------------------------------------


class Handler:
    def __init__(self) -> None:
        self.attached = asyncio.Event()

    def open_turn(self) -> int | None:
        self.attached.set()
        return None

    def acknowledged(self, acknowledged: Acknowledged) -> None:
        raise AssertionError(acknowledged)

    def take(self, frame: KeptDownFrame) -> None:
        raise AssertionError(frame)


def live(
    engine: Callable[[Handler], Coroutine[Any, Any, None]], *sent: bytes, log: str = ""
) -> tuple[list[str], list[UpFrame]]:
    """Run a life whose one connection sends ``sent``; what was raised, and the frames the connection read."""
    Path("engine.log").write_text(log)

    async def run() -> tuple[list[str], list[UpFrame]]:
        handler = Handler()
        delivery = Delivery(engine_id=ENGINE_ID, max_body_bytes=262144, workspace=Path())
        engine_socket = EngineSocket(
            Path(),
            engine_id=ENGINE_ID,
            sdk_version=SDK_VERSION,
            delivery=delivery,
            handler=handler,
            close_timeout_seconds=5,
        )
        joined: list[asyncio.Task[list[UpFrame]]] = []

        async def read() -> list[UpFrame]:
            reader, writer = await asyncio.open_unix_connection("engine.sock")
            writer.write(b"".join(sent))
            frames: list[UpFrame] = []
            while (frame := await read_up_frame(reader, max_body_bytes=262144, fetch=fetch_nothing)) is not None:
                frames.append(frame)
            writer.close()
            return frames

        raised: list[str] = []
        try:
            await life.live(
                Path(),
                start_frame(),
                engine_socket,
                lambda: engine(handler),
                lambda: joined.append(asyncio.create_task(read())),
            )
        except Exception as error:
            raised.append(f"{type(error).__name__}: {error}")
        return raised, await joined[0]

    return asyncio.run(asyncio.wait_for(run(), DEADLINE_SECONDS))


def test_the_engines_planned_end_closes_the_socket_with_no_fatal(home: EngineHome) -> None:
    async def engine(handler: Handler) -> None:
        await handler.attached.wait()

    assert live(engine, ATTACH) == ([], [HELLO])
    assert not Path("engine.sock").exists()


def test_a_home_with_no_log_has_no_last_lines(home: EngineHome) -> None:
    assert engine_log.with_last_lines(Path(), 3, "it stopped") == "it stopped"


def test_the_engines_failure_is_a_fatal_with_the_logs_last_lines(home: EngineHome) -> None:
    async def engine(handler: Handler) -> None:
        await handler.attached.wait()
        raise ValueError("no room")

    raised, frames = live(engine, ATTACH, log="one\ntwo\nthree\nfour\n")

    assert raised == ["ValueError: no room"]
    assert frames == [HELLO, FatalFrame(message="ValueError: no room\ntwo\nthree\nfour")]


def test_a_connections_fault_cancels_the_engine_after_the_fatal(home: EngineHome) -> None:
    ends = []

    async def engine(handler: Handler) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            ends.append(Path("engine.sock").exists())

    # With nothing attached: a holder of another protocol is met at its first frame.
    raised, frames = live(engine, b"what\n")

    assert raised == ["ProtocolFault: a malformed length line: what"]
    assert frames == [FatalFrame(message="ProtocolFault: a malformed length line: what")]
    assert ends == [False]


def test_the_engines_failure_at_its_cancelling_goes_to_the_log_beside_the_fault(
    home: EngineHome, capfd: pytest.CaptureFixture[str]
) -> None:
    async def engine(handler: Handler) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            raise OSError("the subprocess did not end")

    raised, _ = live(engine, ATTACH, b"what\n")

    assert raised == ["ProtocolFault: a malformed length line: what"]
    assert "OSError: the subprocess did not end\n" in capfd.readouterr().err


def test_a_socket_that_cannot_listen_raises_before_the_word(home: EngineHome) -> None:
    Path("engine.sock").mkdir()

    async def run() -> None:
        delivery = Delivery(engine_id=ENGINE_ID, max_body_bytes=262144, workspace=Path())
        engine_socket = EngineSocket(
            Path(),
            engine_id=ENGINE_ID,
            sdk_version=SDK_VERSION,
            delivery=delivery,
            handler=Handler(),
            close_timeout_seconds=5,
        )

        async def engine() -> None:
            raise AssertionError("the engine ran")

        def listening() -> None:
            raise AssertionError("the word was said")

        await life.live(Path(), start_frame(), engine_socket, engine, listening)

    with pytest.raises(OSError, match=r"Address 'engine\.sock' is already in use"):
        asyncio.run(run())
