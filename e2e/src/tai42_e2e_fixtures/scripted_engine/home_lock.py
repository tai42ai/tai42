"""Whether an engine lives on a home: each holds the home's lock for its whole life."""

from __future__ import annotations

import fcntl
from pathlib import Path

from tai42_e2e_fixtures.scripted_engine.paths import lock_path


def engine_lives(home: Path) -> bool:
    """Whether a process holds the engine's lock on ``home``; none does where no start ever made the lock."""
    try:
        lock = lock_path(home).open("rb")
    except FileNotFoundError:
        return False
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False
