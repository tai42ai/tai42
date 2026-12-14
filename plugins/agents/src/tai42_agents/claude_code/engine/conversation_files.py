"""Where a conversation lies on the session's home."""

from __future__ import annotations

from typing import Final

#: The file of the engine's home that holds the id of the conversation Claude Code goes on with.
CONVERSATION_ID_FILE: Final = "sdk-session-id"

#: The directory of the engine's home that a copy of the conversation is born in.
COPY_STORE: Final = "fork"

#: The directory of the session's home that holds a directory of transcripts for each project.
TRANSCRIPTS_DIRECTORY: Final = ".claude/projects"
