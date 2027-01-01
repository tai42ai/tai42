"""The engine's process: one daemon on an engine home, from its start to its end.

The home's lock, ``engine.lock``, is the one fact that an engine lives there. The daemon and its guard hold it
on a descriptor they keep open, so the kernel frees it with the two of them. ``settle`` waits for it and holds it
while it pays what a life left owed, and no daemon starts meanwhile.

The guard is the daemon's parent. It waits for the daemon's end, by whatever signal or crash, and then ends what
is left of the daemon's process group, its Claude Code among it. A signal that would end the guard itself is
passed on to that group, and the guard goes on as at the daemon's end. So the home is free only once the group
has ended, except where the guard is ended by SIGKILL or by a fault it does not catch: the daemon keeps the lock
until it ends, and the lock is then free while a process of its group may still run.

A start is a process of its own: it forks the guard, which forks the daemon, and waits for the daemon's one
word, ``listening``, on a pipe, or joins the daemon another start is bringing up.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import signal
import sys
import time
import traceback
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Final

from .codec import ProtocolFault, read_down_frame, read_up_frame, write_down_frame
from .engine_log import direct_output, with_last_lines
from .engine_socket import SOCKET_NAME, EngineSocket
from .protocol import AttachFrame, FatalFrame, HelloFrame, StartFrame

#: The home's lock file, whose holder is the one engine living on the home.
LOCK_NAME: Final = "engine.lock"
_LISTENING: Final = "listening"

#: How long what a daemon left running has to end by itself.
_LEFT_GRACE_SECONDS: Final = 5
_LEFT_POLL_SECONDS: Final = 0.05

#: The signals no handler takes, and those whose default action ends no process.
_NOT_ENDING: Final = frozenset(
    {
        signal.SIGKILL,
        signal.SIGSTOP,
        signal.SIGCHLD,
        signal.SIGCONT,
        signal.SIGTSTP,
        signal.SIGTTIN,
        signal.SIGTTOU,
        signal.SIGURG,
        signal.SIGWINCH,
    }
)
#: Faults of a process's own code: a handler returns to the instruction that faulted, which faults again.
_FAULTS: Final = frozenset({signal.SIGSEGV, signal.SIGBUS, signal.SIGFPE, signal.SIGILL})

#: The daemon's whole life, in its own process; it calls its second argument once its socket accepts.
type Daemon = Callable[[StartFrame, Callable[[], None]], None]


class StartRefused(Exception):  # noqa: N818 - a refusal answered in its text, its type left out
    """A step before the listen refuses the start; the message is all the start says of it, its type left out."""


def _describe(error: BaseException) -> str:
    return str(error) if isinstance(error, StartRefused) else f"{type(error).__name__}: {error}"


# --- The start ------------------------------------------------------------------------------


def start(engine_home: Path, stdin: bytes, daemon: Daemon) -> int:
    """Have a daemon listen on the home, and return the process's exit status.

    ``stdin`` is the ``start`` frame's bytes. The status is ``0`` once a daemon listens, this start's or
    another's, and ``1`` with the cause on stderr. This returns in the daemon's process and in its guard's too,
    at the end of each: the caller exits with the status in all three.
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


@contextmanager
def no_engine_on(engine_home: Path) -> Iterator[None]:
    """Wait until the home's lock is free, and let no engine start there until the block ends."""
    lock = _open_lock(engine_home)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock)


def _open_lock(engine_home: Path) -> int:
    return os.open(engine_home / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o644)


def _take_lock(engine_home: Path, frame: StartFrame) -> int | None:
    """The descriptor that holds the home's lock, or ``None`` where another daemon answers."""
    lock = _open_lock(engine_home)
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
        writer.write(write_down_frame(AttachFrame(acknowledged=None, turn=None, asks=[], held=[])))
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


async def _fetch_nothing(_path: str) -> bytes:
    raise ValueError("a hello spills nothing")


def _fork_daemon(engine_home: Path, frame: StartFrame, daemon: Daemon, lock: int) -> int:
    said, saying = os.pipe()
    if os.fork() == 0:
        os.close(said)
        return _run_daemon(engine_home, frame, daemon, _Word(saying))
    # The daemon's copy alone keeps the pipe open, and its and its guard's the lock held.
    os.close(saying)
    os.close(lock)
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

    def leave(self) -> None:
        """Leave the word to the process this one forked."""
        self.say("")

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
        _leave_exec(engine_home)
        ending = _ending_signals()
        # Until the guard's handlers stand, a signal that would end it waits.
        signal.pthread_sigmask(signal.SIG_BLOCK, ending)
        guarded = os.fork()
        if guarded != 0:
            word.leave()
            _guard(guarded, ending)
            return 0
        signal.pthread_sigmask(signal.SIG_SETMASK, [])
        # The group of everything the daemon starts, which the guard is not in.
        os.setpgid(0, 0)
        daemon(frame, word.say_listening)
    except BaseException as error:
        if not word.say(_describe(error)):
            traceback.print_exc()
        return 1
    return 0


def _ending_signals() -> set[int]:
    """The signals that would end this process, and that a handler can take."""
    candidates = signal.valid_signals() - _NOT_ENDING - _FAULTS
    return {int(number) for number in candidates if signal.getsignal(number) != signal.SIG_IGN}


def _guard(daemon: int, ending: set[int]) -> None:
    """Wait for the daemon's end, then end the processes left of its group; ``ending`` is passed on to the group."""
    # The daemon makes its group too: whichever comes first, the group is there for what is passed on.
    os.setpgid(daemon, daemon)
    for number in ending:
        signal.signal(number, lambda passed, _: _signal_group(daemon, passed))
    signal.pthread_sigmask(signal.SIG_UNBLOCK, ending)
    # Left unreaped, the daemon keeps its id, so the signal reaches no group but its own.
    os.waitid(os.P_PID, daemon, os.WEXITED | os.WNOWAIT)
    _signal_group(daemon, signal.SIGTERM)
    os.waitpid(daemon, 0)
    deadline = time.monotonic() + _LEFT_GRACE_SECONDS
    while _group_exists(daemon):
        # One that ended and that nobody reaps is here until the deadline as well.
        if time.monotonic() > deadline:
            _signal_group(daemon, signal.SIGKILL)
            return
        time.sleep(_LEFT_POLL_SECONDS)


def _group_exists(group: int) -> bool:
    """Whether a process of the group is left, asked of the kernel with the null signal."""
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    return True


def _signal_group(group: int, number: int) -> None:
    """Send ``number`` to the group; a group with no process left has nothing to signal."""
    with suppress(ProcessLookupError):
        os.killpg(group, number)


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
    message = with_last_lines(engine_home, frame.log_tail_lines, _describe(error))
    await socket.close(FatalFrame(message=message))
    running.cancel()
    await asyncio.wait({running})
    if not running.cancelled() and running.exception() not in (None, error):
        # One error alone is raised; the engine's own, met beside it or at its cancelling, goes to the log.
        traceback.print_exception(running.exception())
    raise error
