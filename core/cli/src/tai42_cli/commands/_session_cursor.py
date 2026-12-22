"""The attach's place in a session's log, kept on disk between runs.

One file per server and session, holding the id of the last frame an attach printed. A server is its
``host[:port]``, so two addresses of one deployment keep a place each.
"""

from __future__ import annotations

import os
from pathlib import Path

import httpx

from tai42_cli.commands._common import seg
from tai42_cli.context import config_path


class SessionCursor:
    """The stored frame id of one session on one server."""

    def __init__(self, server_url: str, session_id: str) -> None:
        """Name the place of ``session_id`` on the server at ``server_url``; nothing is read or written."""
        server = httpx.URL(server_url).netloc.decode("ascii")
        self.path: Path = config_path().parent / "sessions" / server / seg(session_id)

    def read(self) -> str | None:
        """The stored frame id, ``None`` where none is stored."""
        try:
            return self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    def write(self, frame_id: str) -> None:
        """Store ``frame_id`` in place of any stored one; a process ended meanwhile leaves the one or the other."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Named by the process, so two attaches of one session never rename each other's half-written file.
        staged = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        staged.write_text(frame_id, encoding="utf-8")
        staged.replace(self.path)

    def discard(self) -> None:
        """Remove the stored frame id, where one is stored."""
        self.path.unlink(missing_ok=True)


__all__ = ["SessionCursor"]
