"""Claude Code's transcript of a conversation as a case reads it: one row per line, each line ended by a newline."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def transcript_entries(path: Path) -> list[dict[str, Any]]:
    """The rows of Claude Code's transcript ``path``, in order: one per newline, as Claude Code and the engine write
    them (a row may hold U+2028 or another line separator), an empty line holding none.

    What follows the last newline is a row still being written, which may end inside a character, and is not read.

    Raises:
        UnicodeDecodeError: a line before the last newline is not UTF-8.
        json.JSONDecodeError: a line before the last newline is not JSON.
    """
    *lines, _ = path.read_bytes().split(b"\n")
    return [json.loads(line.decode("utf-8")) for line in lines if line]
