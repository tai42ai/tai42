"""The store a copy of the conversation is born in: where its transcripts lie, and the reading of one by pieces.

It is ``fork`` of the engine's home, laid out as Claude Code's own directory is, with one project in it.
"""

from __future__ import annotations

import base64
from pathlib import Path

from .conversation_files import COPY_STORE, projects_directory, transcript_name


def store_path(engine_home: Path) -> Path:
    """The store's own path, what Claude Code's directory is for its transcripts."""
    return engine_home / COPY_STORE


def projects_path(engine_home: Path) -> Path:
    """The directory that holds the project's directory."""
    return projects_directory(store_path(engine_home))


def read_copy(*, engine_home: Path, copy_id: str, offset: int, length: int) -> str:
    """The ``length`` bytes of the copy from ``offset``, fewer where it ends before, base64-encoded.

    Raises:
        OSError: The copy could not be read.
    """
    (project,) = projects_path(engine_home).iterdir()
    with (project / transcript_name(copy_id)).open("rb") as file:
        file.seek(offset)
        return base64.b64encode(file.read(length)).decode("ascii")
