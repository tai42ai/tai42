"""The file ``engine.log`` of the engine's home: what the daemon and Claude Code under it write to their output."""

from __future__ import annotations

import os
from collections import deque
from pathlib import Path
from typing import Final

_FILE_NAME: Final = "engine.log"


def direct_output(engine_home: Path) -> None:
    """Make the log this process's stdout and stderr, and so those of the processes it starts."""
    log = os.open(engine_home / _FILE_NAME, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    os.dup2(log, 1)
    os.dup2(log, 2)
    os.close(log)


def with_last_lines(engine_home: Path, count: int, text: str) -> str:
    """``text`` with the log's last ``count`` lines behind it, none where there is no log."""
    return f"{text}\n{_last_lines(engine_home, count)}".rstrip("\n")


def _last_lines(engine_home: Path, count: int) -> str:
    try:
        with (engine_home / _FILE_NAME).open(encoding="utf-8", errors="backslashreplace") as log:
            return "".join(deque(log, maxlen=count))
    except FileNotFoundError:
        return ""
