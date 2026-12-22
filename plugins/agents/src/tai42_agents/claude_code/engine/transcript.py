"""The transcript Claude Code keeps of a conversation: its entries, a turn's entry and what precedes it.

The file is Claude Code's own, one JSON entry per line; this module only reads it. Claude Code may be writing
it meanwhile.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any, Final

from claude_agent_sdk import project_key_for_directory

from .conversation_files import CLAUDE_CODE_DIRECTORY, projects_directory, transcript_name

type Entry = dict[str, Any]

# The entries that link to one another through ``parentUuid``; every other type stands by itself.
_LINKED_TYPES: Final = frozenset({"user", "assistant", "attachment", "system", "progress"})

# The entries that hold a message of the conversation.
_MESSAGE_TYPES: Final = frozenset({"user", "assistant"})


@dataclass(frozen=True)
class Transcript:
    """What the transcript held at one read."""

    entries: tuple[Entry, ...]
    """Every entry, of every type, in the file's order."""

    def turn_entry(self, message: str) -> Entry | None:
        """The entry of the turn's first message, by the uuid it was sent with; ``None`` where there is none.

        It is the message's own row or, where Claude Code took the message in during a turn already running,
        the attachment that names it, under a uuid of the attachment's own.
        """
        return next((entry for entry in reversed(self.entries) if _holds_message(entry, message)), None)

    def point_before(self, entry: Entry) -> str | None:
        """The uuid of the entry the conversation stood at before ``entry``; ``None`` where nothing precedes it.

        An entry before it that leads back to no message, as a start hook's does, is no point: Claude Code
        passes over it.
        """
        point = entry.get("parentUuid") or None
        if point is None or point not in self.linked:
            return point
        if any(walked["type"] in _MESSAGE_TYPES for walked in walk_back(self.linked, point)):
            return point
        return None

    @cached_property
    def linked(self) -> Mapping[str, Entry]:
        """Each entry that links to the one before it, by its uuid."""
        return {
            entry["uuid"]: entry
            for entry in self.entries
            if entry.get("type") in _LINKED_TYPES and isinstance(entry.get("uuid"), str)
        }


def is_compact_boundary(entry: Entry) -> bool:
    """Whether ``entry`` is the boundary a compaction begins the conversation again at."""
    return entry.get("type") == "system" and entry.get("subtype") == "compact_boundary"


def walk_back(linked: Mapping[str, Entry], uuid: str) -> Iterator[Entry]:
    """The entry of ``uuid`` and each one before it through ``parentUuid``, to a parent ``linked`` lacks or a loop."""
    visited: set[str] = set()
    entry = linked.get(uuid)
    while entry is not None and entry["uuid"] not in visited:
        visited.add(entry["uuid"])
        yield entry
        parent = entry.get("parentUuid")
        entry = linked.get(parent) if isinstance(parent, str) else None


def transcript_path(workspace: Path, conversation_id: str) -> Path:
    """Where Claude Code, run in ``workspace`` under this process's home, keeps the conversation."""
    projects = projects_directory(Path.home() / CLAUDE_CODE_DIRECTORY)
    return projects / project_key_for_directory(workspace) / transcript_name(conversation_id)


def read_transcript(workspace: Path, conversation_id: str | None) -> Transcript:
    """Read the conversation's transcript, in one read of its file.

    It has no entry where Claude Code has written none, nor where there is no conversation, whose id is ``None``.

    Raises:
        OSError: the file is there and could not be read.
        UnicodeDecodeError: as ``parse_transcript``.
    """
    return parse_transcript(read_transcript_content(workspace, conversation_id))


def read_transcript_content(workspace: Path, conversation_id: str | None) -> bytes:
    """The bytes of the conversation's transcript, in one read; none where there is no file or no conversation.

    Raises:
        OSError: the file is there and could not be read.
    """
    if conversation_id is None:
        return b""
    try:
        return transcript_path(workspace, conversation_id).read_bytes()
    except FileNotFoundError:
        return b""


def parse_transcript(content: bytes) -> Transcript:
    """The entries of a transcript's bytes: each line that is a JSON object, in the file's order.

    A line that is no JSON object is no entry, as Claude Code skips a torn or corrupt line.

    Raises:
        UnicodeDecodeError: the bytes are not UTF-8, as a line torn inside a character leaves them: they are
            decoded whole, as the SDK's reader of a transcript decodes them.
    """
    entries = []
    for line in content.decode("utf-8").split("\n"):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return Transcript(tuple(entries))


def _holds_message(entry: Entry, message: str) -> bool:
    match entry:
        case {"type": "user", "uuid": uuid}:
            return uuid == message
        case {"type": "attachment", "attachment": {"type": "queued_command", "source_uuid": uuid}}:
            return uuid == message
    return False
