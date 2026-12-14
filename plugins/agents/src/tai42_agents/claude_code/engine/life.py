"""The engine's process: one daemon on an engine home, from its start to its end.

The home's lock, ``engine.lock``, is the one fact that a daemon lives there. The daemon holds it on a
descriptor it keeps open, so the kernel frees it with the process, however that ends.

A start is a process of its own: it forks the daemon and waits for its one word, ``listening``, on a pipe,
or joins the daemon another start is bringing up.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import sys
import time
import traceback
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any, Final

from .codec import ProtocolFault, read_down_frame, read_up_frame, write_down_frame
from .engine_log import direct_output, last_lines
from .engine_socket import SOCKET_NAME, EngineSocket
from .protocol import AttachFrame, FatalFrame, HelloFrame, StartFrame

_LOCK_NAME: Final = "engine.lock"
_LISTENING: Final = "listening"

#: The daemon's whole life, in its own process; it calls its second argument once its socket accepts.
type Daemon = Callable[[StartFrame, Callable[[], None]], None]


class StartRefused(Exception):  # noqa: N818 - the engine refuses the home as it stands
    """A step before the listen refuses the start; the message is all the start says of it, its type left out."""


def _describe(error: BaseException) -> str:
    return str(error) if isinstance(error, StartRefused) else f"{type(error).__name__}: {error}"


# --- The start ------------------------------------------------------------------------------


def start(engine_home: Path, stdin: bytes, daemon: Daemon) -> int:
    """Have a daemon listen on the home, and return the process's exit status.

    ``stdin`` is the ``start`` frame's bytes. The status is ``0`` once a daemon listens, this start's or
    another's, and ``1`` with the cause on stderr. This returns in the daemon's process too, at the end of
    its life: the caller exits with the status in both.
    """
    try:
        frame = asyncio.run(_read_start_frame(stdin))
        lock = _take_lock(engine_home, frame)
        if lock is None:
            return 0
        return _fork_daemon(engine_home, frame, daemon, lock)
    except Exception as error:
        sys.stderr.write(f"{_describe(error)}\n")
        return 1


async def _read_start_frame(data: bytes) -> StartFrame:
    stream = asyncio.StreamReader()
    stream.feed_data(data)
    stream.feed_eof()
    frame = await read_down_frame(stream)
    if not isinstance(frame, StartFrame):
        raise ProtocolFault("the start's stdin holds no start frame", data)
    return frame


def _take_lock(engine_home: Path, frame: StartFrame) -> int | None:
    """The descriptor that holds the home's lock, or ``None`` where another daemon answers."""
    lock = os.open(engine_home / _LOCK_NAME, os.O_RDWR | os.O_CREAT)
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if asyncio.run(_daemon_answers(engine_home, frame.frame_max_bytes)):
                os.close(lock)
                return None
        else:
            return lock
        time.sleep(frame.lock_wait_interval_seconds)


async def _daemon_answers(engine_home: Path, max_body_bytes: int) -> bool:
    """Whether a daemon answers ``hello``; asked by a holder that has read nothing, the question drops no frame."""
    try:
        reader, writer = await asyncio.open_unix_connection(engine_home / SOCKET_NAME)
    except (FileNotFoundError, ConnectionRefusedError):
        return False
    try:
        writer.write(write_down_frame(AttachFrame(acknowledged=None, turn=None, asks=[])))
        answer = await read_up_frame(reader, max_body_bytes=max_body_bytes, fetch=_fetch_nothing)
    except ConnectionError:
        return False
    except ProtocolFault as fault:
        # A daemon of another protocol ends on the attach above, and its lock is then free.
        sys.stderr.write(f"the daemon on this home does not answer hello: {fault}\n")
        return False
    finally:
        writer.close()
    return isinstance(answer, HelloFrame)


async def _fetch_nothing(path: str) -> bytes:
    raise ValueError("a hello spills nothing")


def _fork_daemon(engine_home: Path, frame: StartFrame, daemon: Daemon, lock: int) -> int:
    said, saying = os.pipe()
    child = os.fork()
    if child == 0:
        os.close(said)
        return _run_daemon(engine_home, frame, daemon, _Word(saying))
    # The daemon's copies alone keep the lock held and the pipe open.
    os.close(saying)
    os.close(lock)
    os.waitpid(child, 0)
    with open(said, encoding="utf-8") as pipe:
        word = pipe.read()
    if word == _LISTENING:
        return 0
    sys.stderr.write(f"{word or "the engine's daemon ended before it listened"}\n")
    return 1


# --- The daemon -----------------------------------------------------------------------------


class _Word:
    """The one thing the daemon says to the start that waits for it."""

    def __init__(self, pipe: int) -> None:
        self._pipe: int | None = pipe

    def say_listening(self) -> None:
        """Say that the socket accepts; a start killed meanwhile hears nothing, and the next joins this daemon."""
        self.say(_LISTENING)

    def say(self, word: str) -> bool:
        """Say ``word``; ``False`` where nobody hears it, the word already said or the start gone."""
        pipe, self._pipe = self._pipe, None
        if pipe is None:
            return False
        try:
            with open(pipe, "w", encoding="utf-8", errors="backslashreplace") as start:
                start.write(word)
        except BrokenPipeError:
            return False
        return True


def _run_daemon(engine_home: Path, frame: StartFrame, daemon: Daemon, word: _Word) -> int:
    try:
        os.setsid()
        if os.fork() != 0:
            os._exit(0)
        _leave_exec(engine_home)
        daemon(frame, word.say_listening)
    except BaseException as error:
        if not word.say(_describe(error)):
            traceback.print_exc()
        return 1
    return 0


def _leave_exec(engine_home: Path) -> None:
    """Let go of the stdio of the exec that started this process, which ends with its start."""
    nothing = os.open(os.devnull, os.O_RDONLY)
    os.dup2(nothing, 0)
    os.close(nothing)
    direct_output(engine_home)


async def live(
    engine_home: Path,
    frame: StartFrame,
    socket: EngineSocket,
    engine: Callable[[], Coroutine[Any, Any, None]],
    listening: Callable[[], None],
) -> None:
    """Listen, run ``engine`` to its end, and close the socket.

    A failure of the engine's or of its connection ends both: it is the connection's last frame, a
    ``fatal`` with the log's last lines, and is raised once the engine has been cancelled.
    """
    await socket.listen()
    listening()
    running = asyncio.create_task(engine())
    await asyncio.wait({running, socket.fault}, return_when=asyncio.FIRST_COMPLETED)
    errors = [ended.exception() for ended in (socket.fault, running) if ended.done()]
    error = next((error for error in errors if error is not None), None)
    if error is None:
        await socket.close()
        return
    tail = last_lines(engine_home, frame.log_tail_lines)
    await socket.close(FatalFrame(message=f"{_describe(error)}\n{tail}".rstrip("\n")))
    running.cancel()
    await asyncio.wait({running})
    if not running.cancelled() and running.exception() not in (None, error):
        # One error alone is raised; the engine's own, met beside it or at its cancelling, goes to the log.
        traceback.print_exception(running.exception())
    raise error
