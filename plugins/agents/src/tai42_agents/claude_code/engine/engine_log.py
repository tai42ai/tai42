"""The file ``engine.log`` of the engine's home: what the daemon and Claude Code under it write to their output."""

from __future__ import annotations

import os
from collections import deque
from pathlib import Path
from typing import Final

_FILE_NAME: Final = "engine.log"


def direct_output(engine_home: Path) -> None:
    """Make the log this process's stdout and stderr, and so those of the processes it starts."""
    log = os.open(engine_home / _FILE_NAME, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    os.dup2(log, 1)
    os.dup2(log, 2)
    os.close(log)


def last_lines(engine_home: Path, count: int) -> str:
    """The log's last ``count`` lines, none where there is no log."""
    try:
        with (engine_home / _FILE_NAME).open(encoding="utf-8", errors="backslashreplace") as log:
            return "".join(deque(log, maxlen=count))
    except FileNotFoundError:
        return ""
