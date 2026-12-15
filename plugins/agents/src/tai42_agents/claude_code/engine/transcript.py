"""The transcript Claude Code keeps of a conversation: its entries, a turn's entry and what precedes it.

The file is Claude Code's own, one JSON entry per line; this module only reads it. Claude Code may be writing
it meanwhile.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from claude_agent_sdk import get_session_messages, project_key_for_directory

from .conversation_files import CLAUDE_CODE_DIRECTORY, projects_directory, transcript_name

type Entry = dict[str, Any]

# The entries that link to one another through ``parentUuid``; every other type stands by itself.
_LINKED_TYPES: Final = frozenset({"user", "assistant", "attachment", "system", "progress"})


@dataclass(frozen=True)
class Transcript:
    """What the transcript held at one read."""

    entries: tuple[Entry, ...]
    """Every entry, of every type, in the file's order."""

    chain: frozenset[str]
    """The uuids of the conversation as it stands: its newest message and every entry that leads to it."""

    def turn_entry(self, message: str) -> Entry | None:
        """The entry of the turn's first message, by the uuid it was sent with; ``None`` where there is none.

        It is the message's own row or, where Claude Code took the message in during a turn already running,
        the attachment that names it, under a uuid of the attachment's own.
        """
        return next((entry for entry in reversed(self.entries) if _holds_message(entry, message)), None)


def transcript_path(workspace: Path, conversation_id: str) -> Path:
    """Where Claude Code, run in ``workspace`` under this process's home, keeps the conversation."""
    projects = projects_directory(Path.home() / CLAUDE_CODE_DIRECTORY)
    return projects / project_key_for_directory(workspace) / transcript_name(conversation_id)


def read_transcript(workspace: Path, conversation_id: str | None) -> Transcript:
    """Read the conversation's transcript.

    It has no entry where Claude Code has written none, nor where there is no conversation, whose id is ``None``.

    A line that is not UTF-8 or is no JSON object is no entry, as Claude Code skips a torn or corrupt line.

    Raises:
        OSError: the file is there and could not be read.
        UnicodeDecodeError: a line is not UTF-8: the SDK's read of the newest message decodes the file whole.
    """
    if conversation_id is None:
        return Transcript((), frozenset())
    # The SDK's read comes first: what is written between the two is then missing from the chain alone, and
    # the chain's newest message is always among the entries.
    messages = get_session_messages(conversation_id, directory=str(workspace))
    entries = _read_entries(transcript_path(workspace, conversation_id))
    return Transcript(entries, _walk_back(entries, messages[-1].uuid) if messages else frozenset())


def point_before(entry: Entry) -> str | None:
    """The uuid of the entry the conversation stood at before ``entry``; ``None`` where nothing precedes it."""
    return entry.get("parentUuid") or None


def _read_entries(path: Path) -> tuple[Entry, ...]:
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return ()
    entries = []
    # Each line on its own: a write cut short tears its line alone, inside a character too.
    for line in content.split(b"\n"):
        try:
            entry = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return tuple(entries)


def _holds_message(entry: Entry, message: str) -> bool:
    match entry:
        case {"type": "user", "uuid": uuid}:
            return uuid == message
        case {"type": "attachment", "attachment": {"type": "queued_command", "source_uuid": uuid}}:
            return uuid == message
    return False


def _walk_back(entries: tuple[Entry, ...], newest: str) -> frozenset[str]:
    linked = {
        entry["uuid"]: entry
        for entry in entries
        if entry.get("type") in _LINKED_TYPES and isinstance(entry.get("uuid"), str)
    }
    visited: set[str] = set()
    entry = linked.get(newest)
    while entry is not None and entry["uuid"] not in visited:
        visited.add(entry["uuid"])
        parent = point_before(entry)
        entry = None if parent is None else linked.get(parent)
    return frozenset(visited)
