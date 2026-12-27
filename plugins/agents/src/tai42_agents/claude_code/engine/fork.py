"""The copy of the conversation another session goes on from.

The copy is made from the transcript as one read found it, by the SDK's fork over its rows in memory, and
written in a store of its own: the one Claude Code lists and resumes from is never written. A daemon may be
running meanwhile. One fork at a time uses the store, and the next one removes whatever an earlier one left there.
"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Mapping, Sequence
from enum import Enum, auto
from pathlib import Path
from typing import Any, Final, cast

from claude_agent_sdk import (
    InMemorySessionStore,
    SessionStoreEntry,
    fork_session_via_store,
    project_key_for_directory,
)

from .conversation_end import read_conversation_end, read_cut_rows
from .conversation_files import transcript_name
from .copy_store import projects_path, store_path
from .redaction import read_placed_values, redact_content
from .transcript import (
    Entry,
    Transcript,
    is_compact_boundary,
    parse_transcript,
    read_transcript_content,
    transcript_path,
)
from .turn_point import find_turn_point
from .turns_ledger import RecordedTurns, TurnsLedger

# The members of a compaction boundary's ``compactMetadata`` that name the rows it kept.
_KEPT_ROW_NAMES: Final = frozenset({"preservedSegment", "preservedMessages"})


class _Extent(Enum):
    """How much is copied where no entry ends the copy."""

    WHOLE = auto()
    NOTHING = auto()


async def copy_conversation(
    *, engine_home: Path, workspace: Path, conversation_id: str | None, turn: int | None
) -> str:
    """Copy the conversation as it stood before ``turn``, or as it stands where that is ``None``.

    It holds nothing a rewind dropped and, as it stands, nothing of a turn the engine began by itself and the
    session has not opened.
    The placed values a rewrite of the store is owed for are redacted in what is copied.

    Returns:
        ``<the copy's id> <its size in bytes> <the name of its project's directory>``; empty where there is
        nothing to copy.

    Raises:
        NoTurnPointError: The conversation has no point before ``turn``.
        RedactionFailed: The placed values could not be read.
        Exception: A file could not be read or written, or the SDK refused the copy.
    """
    store = store_path(engine_home)
    if store.exists():
        shutil.rmtree(store)
    if conversation_id is None:
        return ""
    recorded = TurnsLedger(engine_home).read()
    content = read_transcript_content(workspace, conversation_id)
    if values := read_placed_values(engine_home):
        # Before the SDK reads it: the title it gives the copy may hold a value cut short, which no search finds.
        content = redact_content(content, values)
    transcript = parse_transcript(content)
    cut_rows = read_cut_rows(transcript)
    if turn is None:
        last_entry = _last_entry_as_it_stands(recorded, transcript, cut_rows)
    else:
        last_entry = find_turn_point(turn, recorded.first_message(turn), transcript).point or _Extent.NOTHING
    if last_entry is _Extent.NOTHING:
        return ""
    up_to = None if last_entry is _Extent.WHOLE else last_entry
    kept = [entry for entry in transcript.entries if entry.get("uuid") not in cut_rows]
    copied = await _copy_rows(kept, workspace, conversation_id, up_to)
    if copied is None:
        return ""
    copy_id, entries = copied
    project = projects_path(engine_home) / transcript_path(workspace, conversation_id).parent.name
    size = _write_copy(project / transcript_name(copy_id), _follow_kept_rows(entries))
    return f"{copy_id} {size} {project.name}"


def _last_entry_as_it_stands(
    recorded: RecordedTurns, transcript: Transcript, cut_rows: frozenset[str]
) -> str | _Extent:
    for message in recorded.unopened:
        # Without an entry Claude Code has written nothing of that turn; with one a cut dropped, the turn is gone.
        if (entry := transcript.turn_entry(message)) is not None and entry["uuid"] not in cut_rows:
            return transcript.point_before(entry) or _Extent.NOTHING
    end = read_conversation_end(transcript)
    if end.entry is None:
        return _Extent.NOTHING
    return end.entry if end.is_recorded else _Extent.WHOLE


async def _copy_rows(
    rows: Sequence[Entry], workspace: Path, conversation_id: str, last_entry: str | None
) -> tuple[str, list[Entry]] | None:
    """The copy's id and entries, up to ``last_entry`` or of all; ``None`` where the SDK finds no message to copy."""
    memory = InMemorySessionStore()
    project_key = project_key_for_directory(workspace)
    await memory.append(
        {"project_key": project_key, "session_id": conversation_id}, cast("list[SessionStoreEntry]", list(rows))
    )
    try:
        forked = await fork_session_via_store(
            memory, conversation_id, directory=str(workspace), up_to_message_id=last_entry
        )
    except ValueError as error:
        # The SDK raises its other refusals as the same type.
        if str(error) != f"Session {conversation_id} has no messages to fork":
            raise
        return None
    entries = await memory.load({"project_key": project_key, "session_id": forked.session_id})
    return forked.session_id, cast("list[Entry]", entries)


def _follow_kept_rows(entries: list[Entry]) -> list[Entry]:
    """Name the copy's own rows where a compaction's boundary names the rows it kept.

    The SDK gives each copied row a uuid of its own and keeps the source's beside it, but leaves a boundary
    naming the source's; an id no copied row came from stays as it is.
    """
    boundaries = [at for at, entry in enumerate(entries) if is_compact_boundary(entry)]
    if not boundaries:
        return entries
    copied = {entry["forkedFrom"]["messageUuid"]: entry["uuid"] for entry in entries if "forkedFrom" in entry}
    for at in boundaries:
        metadata: dict[str, Any] = entries[at]["compactMetadata"]
        for name in _KEPT_ROW_NAMES.intersection(metadata):
            metadata[name] = {key: _followed(value, copied) for key, value in metadata[name].items()}
    return entries


def _followed(ids: str | list[str], copied: Mapping[str, str]) -> str | list[str]:
    if isinstance(ids, list):
        return [copied.get(uuid, uuid) for uuid in ids]
    return copied.get(ids, ids)


def _write_copy(copy: Path, entries: Sequence[Entry]) -> int:
    """Write the copy, one line per entry in the SDK's own form, readable by its owner alone; its size."""
    content = "".join(f"{json.dumps(entry, separators=(',', ':'))}\n" for entry in entries).encode()
    copy.parent.mkdir(parents=True)
    with os.fdopen(os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
        file.write(content)
    return len(content)
