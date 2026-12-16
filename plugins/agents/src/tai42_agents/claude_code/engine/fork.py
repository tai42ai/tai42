"""The copy of the conversation another session goes on from.

The copy is born in a store of its own, from the transcript as it was read into
that store: the one Claude Code lists and resumes from is never written. A daemon may be running meanwhile.
One fork at a time uses the store, and the next one removes whatever an earlier one left there.
"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from enum import Enum, auto
from pathlib import Path
from typing import Final

from claude_agent_sdk import fork_session

from .conversation_end import read_conversation_end, read_cut_rows
from .conversation_files import transcript_name
from .copy_store import projects_path, store_path
from .redaction import read_placed_values, redact_file
from .transcript import Transcript, is_compact_boundary, read_transcript, transcript_path
from .turn_point import find_turn_point
from .turns_ledger import RecordedTurns, TurnsLedger

_STORE_VARIABLE: Final = "CLAUDE_CONFIG_DIR"

# The members of a compaction boundary's ``compactMetadata`` that name the rows it kept.
_KEPT_ROW_NAMES: Final = frozenset({"preservedSegment", "preservedMessages"})

# The line ends of ``str.splitlines`` that JSON leaves as they are inside a string, each with its JSON escape.
_RAW_LINE_ENDS: Final = tuple((end.encode(), json.dumps(end)[1:-1].encode()) for end in "\x85\u2028\u2029")


class _Extent(Enum):
    """How much is copied where no entry ends the copy."""

    WHOLE = auto()
    NOTHING = auto()


def copy_conversation(*, engine_home: Path, workspace: Path, conversation_id: str | None, turn: int | None) -> str:
    """Copy the conversation as it stood before ``turn``, or as it stands where that is ``None``.

    As it stands, it holds nothing of a turn the engine began by itself and the session has not opened.
    The placed values a rewrite of the store is owed for are redacted in the copy.

    Returns:
        ``<the copy's id> <its size in bytes> <the name of its project's directory>``; empty where there is
        nothing to copy.

    Raises:
        NoTurnPointError: The conversation has no point before ``turn``.
        RedactionFailed: The placed values could not be read, or the copy not be redacted.
        Exception: A file could not be read or written, or the SDK refused the copy.
    """
    store = store_path(engine_home)
    if store.exists():
        shutil.rmtree(store)
    recorded = TurnsLedger(engine_home).read()
    transcript = read_transcript(workspace, conversation_id)
    if turn is None:
        last_entry = _last_entry_as_it_stands(recorded, transcript)
    else:
        last_entry = find_turn_point(turn, recorded.first_message(turn), transcript).point or _Extent.NOTHING
    if conversation_id is None or last_entry is _Extent.NOTHING:
        return ""
    values = read_placed_values(engine_home)
    kept = transcript_path(workspace, conversation_id)
    project = projects_path(engine_home) / kept.parent.name
    _read_into_store(project, kept, values)
    up_to = None if last_entry is _Extent.WHOLE else last_entry
    copy_id = _copy_in_store(store, workspace, conversation_id, up_to)
    if copy_id is None:
        shutil.rmtree(store)
        return ""
    copy = project / transcript_name(copy_id)
    _follow_kept_rows(copy)
    size = copy.stat().st_size
    return f"{copy_id} {size} {project.name}"


def _last_entry_as_it_stands(recorded: RecordedTurns, transcript: Transcript) -> str | _Extent:
    cut_rows = read_cut_rows(transcript)
    for message in recorded.unopened:
        # Without an entry Claude Code has written nothing of that turn; with one a cut dropped, the turn is gone.
        if (entry := transcript.turn_entry(message)) is not None and entry["uuid"] not in cut_rows:
            return transcript.point_before(entry) or _Extent.NOTHING
    end = read_conversation_end(transcript)
    if end.entry is None:
        return _Extent.NOTHING
    return end.entry if end.is_recorded else _Extent.WHOLE


def _read_into_store(project: Path, transcript: Path, values: Collection[str]) -> None:
    project.mkdir(parents=True)
    source = project / transcript.name
    shutil.copy(transcript, source)
    if values:
        # Before the SDK reads it: the title it gives the copy may hold a value cut short, which no search finds.
        redact_file(source, values)
    content = source.read_bytes()
    for raw, escaped in _RAW_LINE_ENDS:
        # The SDK's copy ends a line at each of them, and drops the entry it has torn.
        content = content.replace(raw, escaped)
    source.write_bytes(content)


def _copy_in_store(store: Path, workspace: Path, conversation_id: str, last_entry: str | None) -> str | None:
    """The id of the copy up to ``last_entry``, or of all; ``None`` where the SDK finds no message to copy."""
    try:
        with _sdk_store_at(store):
            return fork_session(conversation_id, directory=str(workspace), up_to_message_id=last_entry).session_id
    except ValueError as error:
        # The SDK raises its other refusals as the same type.
        if str(error) != f"Session {conversation_id} has no messages to fork":
            raise
        return None


def _follow_kept_rows(copy: Path) -> None:
    """Name the copy's own rows where a compaction's boundary names the rows it kept.

    The SDK gives each copied row a uuid of its own and keeps the source's beside it, but leaves a boundary
    naming the source's; an id no copied row came from stays as it is.
    """
    lines = copy.read_bytes().split(b"\n")
    rows = {at: json.loads(line) for at, line in enumerate(lines) if line}
    boundaries = [at for at, row in rows.items() if is_compact_boundary(row)]
    if not boundaries:
        return
    copied = {row["forkedFrom"]["messageUuid"]: row["uuid"] for row in rows.values() if "forkedFrom" in row}
    for at in boundaries:
        metadata = rows[at]["compactMetadata"]
        for name in _KEPT_ROW_NAMES.intersection(metadata):
            metadata[name] = {key: _followed(value, copied) for key, value in metadata[name].items()}
        # The SDK's own form of a copied row.
        lines[at] = json.dumps(rows[at], separators=(",", ":")).encode()
    copy.write_bytes(b"\n".join(lines))


def _followed(ids: str | list[str], copied: Mapping[str, str]) -> str | list[str]:
    if isinstance(ids, list):
        return [copied.get(uuid, uuid) for uuid in ids]
    return copied.get(ids, ids)


@contextmanager
def _sdk_store_at(store: Path) -> Iterator[None]:
    """Have the SDK read and write its transcripts in ``store``; it looks the variable up at each call."""
    before = os.environ.get(_STORE_VARIABLE)
    os.environ[_STORE_VARIABLE] = str(store)
    try:
        yield
    finally:
        if before is None:
            del os.environ[_STORE_VARIABLE]
        else:
            os.environ[_STORE_VARIABLE] = before
