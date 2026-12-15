"""Where the engine's home is, and its socket and its lock on it."""

from __future__ import annotations

from pathlib import Path
from typing import Final

from engine.engine_socket import SOCKET_NAME
from engine.life import LOCK_NAME

#: The engine's home: the directory every command of the engine runs in. Relative, so that its depth never
#: counts against the 107 bytes a socket's path may have.
ENGINE_HOME: Final = Path()


def socket_path(home: Path) -> Path:
    """The daemon's socket."""
    return home / SOCKET_NAME


def lock_path(home: Path) -> Path:
    """The lock the daemon holds for its whole life."""
    return home / LOCK_NAME
