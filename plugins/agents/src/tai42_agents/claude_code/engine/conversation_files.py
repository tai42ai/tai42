"""Where a conversation lies: the engine's files of it, and Claude Code's own layout under a home."""

from __future__ import annotations

from pathlib import Path
from typing import Final

#: The file of the engine's home that holds the id of the conversation Claude Code goes on with.
CONVERSATION_ID_FILE: Final = "sdk-session-id"

#: The directory of the engine's home that a copy of the conversation is born in.
COPY_STORE: Final = "fork"

#: The directory of a home that is Claude Code's own: its transcripts and every other file it keeps.
CLAUDE_CODE_DIRECTORY: Final = ".claude"


def projects_directory(claude_code_directory: Path) -> Path:
    """The directory of Claude Code's directory that holds a directory of transcripts for each project."""
    return claude_code_directory / "projects"


def transcript_name(conversation_id: str) -> str:
    """The name of the conversation's transcript in its project's directory."""
    return f"{conversation_id}.jsonl"
