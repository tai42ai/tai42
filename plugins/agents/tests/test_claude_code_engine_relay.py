"""The relay as the process the holder runs: what it copies each way, its output bound, and its ends."""

from __future__ import annotations

import asyncio
import fcntl
import os
import socket
import subprocess
import sys
import termios
import threading
from collections.abc import Iterator

import pytest

from tai42_agents.claude_code.engine.codec import frame_bytes, read_up_frame, write_down_frame, write_up_frame
from tai42_agents.claude_code.engine.protocol import (
    AttachFrame,
    EngineEvent,
    EventFrame,
    HelloFrame,
    InterruptFrame,
    RelayEndFrame,
    TakenFrame,
    UpFrame,
)
from tai42_agents.claude_code.engine.relay import EXIT_NO_DAEMON

from ._engine_home import ENGINE_ID, SDK_VERSION, EngineHome
from ._waits import DEADLINE_SECONDS, wait_until

ATTACH = write_down_frame(AttachFrame(acknowledged=None, turn=None, asks=[], held=[]))
HELLO = HelloFrame(engine_id=ENGINE_ID, sdk_version=SDK_VERSION, state="idle", unanswered=[])
RELAY_END = frame_bytes(b'{"v":2,"type":"relay_end"}')


class Daemon:
    """The daemon's end of the socket, played by the test."""

    def __init__(self) -> None:
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind("engine.sock")
        self._listener.listen()
        self._listener.settimeout(DEADLINE_SECONDS)

    def accept(self) -> socket.socket:
        connection, _ = self._listener.accept()
        connection.settimeout(DEADLINE_SECONDS)
        return connection

    def close(self) -> None:
        self._listener.close()


@pytest.fixture
def daemon(daemon_home: EngineHome) -> Iterator[Daemon]:
    daemon = Daemon()
    yield daemon
    daemon.close()


def result(relay: subprocess.Popen[bytes], stdin: bytes | None = None) -> tuple[int, bytes, str]:
    """The relay's exit status, stdout and stderr, its stdin ended after ``stdin``."""
    stdout, stderr = relay.communicate(stdin, timeout=DEADLINE_SECONDS)
    return relay.returncode, stdout, stderr.decode()


def end(relay: subprocess.Popen[bytes]) -> tuple[int, bytes, str]:
    """The same of a relay that ends while its stdin is open."""
    assert relay.stdout is not None
    stdout = relay.stdout.read()
    relay.wait(timeout=DEADLINE_SECONDS)
    assert relay.stderr is not None
    return relay.returncode, stdout, relay.stderr.read().decode()


def write(relay: subprocess.Popen[bytes], data: bytes) -> None:
    assert relay.stdin is not None
    relay.stdin.write(data)
    relay.stdin.flush()


def read(relay: subprocess.Popen[bytes], size: int) -> bytes:
    assert relay.stdout is not None
    return relay.stdout.read(size)


def frames(data: bytes) -> list[UpFrame]:
    async def fetch(path: str) -> bytes:
        raise AssertionError(f"read {path}")

    async def run() -> list[UpFrame]:
        stream = asyncio.StreamReader()
        stream.feed_data(data)
        stream.feed_eof()
        found = []
        while (frame := await read_up_frame(stream, max_body_bytes=262144, fetch=fetch)) is not None:
            found.append(frame)
        return found

    return asyncio.run(run())


# --- With the engine's daemon ---------------------------------------------------------------


def event(seq: int, text: str) -> EventFrame:
    return EventFrame(seq=seq, turn=1, event=EngineEvent(name="message", data={"text": text}))


def test_a_relay_carries_the_holders_frames_and_the_daemons_until_its_stdin_ends(daemon_home: EngineHome) -> None:
    daemon_home.start(events=["one"])
    relay = daemon_home.run("attach")
    write(relay, ATTACH + write_down_frame(InterruptFrame(id="d-1", turn=1)))
    expected = [HELLO, event(1, "one"), TakenFrame(id="d-1")]
    size = sum(len(data) for data in _written(expected))

    data = read(relay, size)

    assert frames(data) == expected
    assert result(relay) == (0, b"", "")


def _written(up: list[UpFrame]) -> list[bytes]:
    return [write_up_frame(frame, max_body_bytes=262144, store={}.__setitem__) for frame in up]


def test_the_frame_a_relay_ended_before_is_presented_on_the_next(daemon_home: EngineHome) -> None:
    daemon_home.start(events=["x" * 500, "y" * 500])
    hello, first, second = _written([HELLO, event(1, "x" * 500), event(2, "y" * 500)])
    bound = len(hello) + len(first) + len(second) + len(RELAY_END) - 1

    relay = daemon_home.run("attach", output_bytes=bound)
    write(relay, ATTACH)
    status, stdout, stderr = end(relay)

    assert (status, stderr) == (0, "")
    assert frames(stdout) == [HELLO, event(1, "x" * 500), RelayEndFrame()]
    assert len(stdout) <= bound
    relay = daemon_home.run("attach")
    write(relay, write_down_frame(AttachFrame(acknowledged=f"{ENGINE_ID}/1", turn=None, asks=[], held=[])))
    assert read(relay, len(hello) + len(second)) == hello + second


# --- With no daemon -------------------------------------------------------------------------


def test_a_home_with_no_socket_has_its_own_exit_status(daemon_home: EngineHome) -> None:
    assert result(daemon_home.run("attach")) == (
        EXIT_NO_DAEMON,
        b"",
        "no engine answers on this home: FileNotFoundError: [Errno 2] No such file or directory\n",
    )


def test_a_socket_nothing_accepts_on_has_the_same_exit_status(daemon_home: EngineHome, daemon: Daemon) -> None:
    daemon.close()

    assert result(daemon_home.run("attach")) == (
        EXIT_NO_DAEMON,
        b"",
        "no engine answers on this home: ConnectionRefusedError: [Errno 111] Connection refused\n",
    )


def test_a_relay_whose_output_bound_is_no_number_fails(daemon_home: EngineHome) -> None:
    status, stdout, stderr = result(daemon_home.run("attach", output_bytes="unset"))

    assert (status, stdout) == (1, b"")
    assert stderr.endswith("ValueError: invalid literal for int() with base 10: 'unset'\n")


# --- The copy, against a daemon the test plays ----------------------------------------------


def test_the_frame_that_meets_the_bound_exactly_is_carried_and_the_next_is_not(
    daemon_home: EngineHome, daemon: Daemon
) -> None:
    frame = frame_bytes(b"x" * 1000)
    relay = daemon_home.run("attach", output_bytes=2 * len(frame) + len(RELAY_END))
    connection = daemon.accept()
    connection.sendall(frame * 2)
    assert read(relay, 2 * len(frame)) == frame * 2
    assert relay.poll() is None

    connection.sendall(frame)

    assert end(relay) == (0, RELAY_END, "")
    connection.close()


@pytest.mark.parametrize("spare", [0, -1])
def test_what_is_no_length_line_is_forwarded_as_it_came_within_the_bound(
    daemon_home: EngineHome, daemon: Daemon, spare: int
) -> None:
    frame = frame_bytes(b"{}")
    relay = daemon_home.run("attach", output_bytes=len(frame) + len(b"what\n") + len(RELAY_END) + spare)
    with daemon.accept() as connection:
        connection.sendall(frame + b"what\n" + frame)

        assert end(relay) == (0, frame + (b"what\n" if spare == 0 else RELAY_END), "")


def test_the_daemons_end_ends_the_relay_after_its_whole_frames(daemon_home: EngineHome, daemon: Daemon) -> None:
    frame = frame_bytes(b"{}")
    relay = daemon_home.run("attach")
    with daemon.accept() as connection:
        connection.sendall(frame + b"99\n{")

    assert end(relay) == (0, frame, "")


def test_a_daemon_that_ends_with_the_holders_bytes_unread_ends_the_relay(
    daemon_home: EngineHome, daemon: Daemon
) -> None:
    relay = daemon_home.run("attach")
    with daemon.accept() as connection:
        write(relay, ATTACH)
        assert connection.recv(1) == ATTACH[:1]

    assert end(relay) == (0, b"", "")


def test_the_daemons_last_frames_are_carried_whatever_the_holder_still_sends(
    daemon_home: EngineHome, daemon: Daemon
) -> None:
    last = frame_bytes(b"x" * 600000)
    relay = daemon_home.run("attach")
    connection = daemon.accept()
    write(relay, ATTACH)
    assert connection.recv(len(ATTACH)) == ATTACH
    # The holder reads nothing yet, so the frame is still on its way when the daemon has gone.
    connection.sendall(last)
    connection.close()
    for _ in range(50):
        write(relay, ATTACH)

    assert end(relay) == (0, last, "")


def test_the_whole_frames_read_before_a_reset_are_carried(daemon_home: EngineHome, daemon: Daemon) -> None:
    # More than the holder's pipe and the relay's writer take while the holder does not read, and little enough for the
    # relay to read it all: it meets the reset with frames in hand.
    sent = b"".join(frame_bytes(f"{number:01000}".encode()) for number in range(160))
    relay = daemon_home.run("attach")
    connection = daemon.accept()
    write(relay, ATTACH)
    assert connection.recv(1, socket.MSG_PEEK) == ATTACH[:1]
    connection.sendall(sent)
    wait_until(lambda: _untaken_bytes(connection) == 0)
    # What the relay sent is unread, so the close resets the connection.
    connection.close()

    assert end(relay) == (0, sent, "")


def _untaken_bytes(connection: socket.socket) -> int:
    """The bytes sent on ``connection`` that its other end has not read."""
    return int.from_bytes(fcntl.ioctl(connection, termios.TIOCOUTQ, bytes(4)), sys.byteorder)


def test_a_down_frame_of_any_size_arrives_whole(daemon_home: EngineHome, daemon: Daemon) -> None:
    sent = frame_bytes(os.urandom(1 << 20))
    relay = daemon_home.run("attach")
    received = bytearray()
    holder = threading.Thread(target=write, args=(relay, sent))
    with daemon.accept() as connection:
        holder.start()
        while len(received) < len(sent):
            received += connection.recv(1 << 16)
    holder.join()

    assert received == sent


def test_a_holder_that_stops_reading_ends_the_relay(daemon_home: EngineHome, daemon: Daemon) -> None:
    relay = daemon_home.run("attach")
    assert relay.stdout is not None
    with daemon.accept() as connection:
        relay.stdout.close()

        with pytest.raises(ConnectionError):
            _send_without_end(connection)

    assert relay.wait(timeout=DEADLINE_SECONDS) == 0


def _send_without_end(connection: socket.socket) -> None:
    while True:
        connection.sendall(frame_bytes(b"x" * 100))
