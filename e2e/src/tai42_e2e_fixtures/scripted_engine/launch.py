"""The daemon's start: one daemon to a home by its lock, and the pipe that tells the exec how the start ended."""

from __future__ import annotations

import asyncio
import fcntl
import os
import sys
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

from tai42_e2e_fixtures.scripted_engine.owed_steps import StartRefusedError
from tai42_e2e_fixtures.scripted_engine.paths import lock_path, socket_path
from tai42_e2e_fixtures.scripted_engine.relay import daemon_answers

_LISTENING = b"listening"


def start_daemon(
    home: Path,
    *,
    lock_wait_interval_seconds: float,
    before_listen: Callable[[], None],
    live: Callable[[Callable[[], None]], Coroutine[Any, Any, int]],
) -> int:
    """Start the home's daemon, or join the start another process is making; the exec's exit code.

    ``live`` is the daemon's life: it calls what it is given once its socket accepts, and returns the
    daemon's exit code.
    """
    # Held by every copy of the descriptor: the daemon's keeps it until the daemon's process ends.
    lock = os.open(lock_path(home), os.O_RDWR | os.O_CREAT, 0o600)
    while not _take(lock):
        if asyncio.run(daemon_answers(home)):
            return 0
        time.sleep(lock_wait_interval_seconds)  # noqa: TID251 — the engine's own wait between two asks
    socket_path(home).unlink(missing_ok=True)
    words, tell = os.pipe()
    starter = os.fork()
    if starter == 0:
        os.close(words)
        _become_daemon()
        _run_daemon(tell, before_listen, live)
    os.close(tell)
    os.close(lock)
    os.waitpid(starter, 0)
    with os.fdopen(words, "rb") as pipe:
        told = pipe.read()
    if told == _LISTENING:
        return 0
    print(told.decode() or "the engine's daemon ended before it listened", file=sys.stderr)
    return 1


def _take(lock: int) -> bool:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _become_daemon() -> None:
    """Leave the exec: its session, its process and its stdio."""
    os.setsid()
    if os.fork() != 0:
        os._exit(0)
    null = os.open(os.devnull, os.O_RDWR)
    for stdio in (0, 1, 2):
        os.dup2(null, stdio)
    os.close(null)


def _run_daemon(
    tell: int, before_listen: Callable[[], None], live: Callable[[Callable[[], None]], Coroutine[Any, Any, int]]
) -> None:
    """Live the daemon's life and end its process."""
    listened = False

    def listening() -> None:
        nonlocal listened
        listened = True
        os.write(tell, _LISTENING)
        os.close(tell)

    try:
        before_listen()
        code = asyncio.run(live(listening))
    except BaseException as error:
        if not listened:
            refused = isinstance(error, StartRefusedError)
            os.write(tell, (str(error) if refused else f"{type(error).__name__}: {error}").encode())
        code = 1
    os._exit(code)
