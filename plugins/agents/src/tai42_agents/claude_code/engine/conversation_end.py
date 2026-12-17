"""The conversation's end, where a plain resume goes on from, and the record that cuts the conversation there.

Both are read from the transcript alone, as Claude Code reads them when it loads the conversation: the end is
the file's last stored row, or the point the last record marked ``explicit`` names where no stored row follows
that record. A rewind cuts the conversation by appending such a record, which names the first entry it drops.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from .transcript import Entry, Transcript, is_compact_boundary, walk_back

_RECORD_TYPE: Final = "last-prompt"

# The rows Claude Code stores of the conversation; a sidechain's, a file snapshot and a fork's briefing are none.
_STORED_TYPES: Final = frozenset({"user", "assistant", "attachment", "system"})


@dataclass(frozen=True)
class ConversationEnd:
    """Where a plain resume goes on from."""

    entry: str | None
    """The uuid of the end's entry; ``None`` is the empty conversation."""

    is_recorded: bool
    """Whether a record sets it, rather than the file's last stored row."""


def read_conversation_end(transcript: Transcript) -> ConversationEnd:
    """Where a plain resume of the conversation ``transcript`` holds goes on from."""
    end = ConversationEnd(None, is_recorded=False)
    for entry in transcript.entries:
        if _is_stored_row(entry):
            end = ConversationEnd(entry["uuid"], is_recorded=False)
        elif entry.get("type") == _RECORD_TYPE and entry.get("explicit") is True:
            leaf = entry.get("leafUuid")
            end = ConversationEnd(leaf if isinstance(leaf, str) else None, is_recorded=True)
    return end


def read_conversation_chain(transcript: Transcript, end: ConversationEnd) -> frozenset[str]:
    """The uuids of the conversation a resume loads: the end and every entry that leads back from it.

    Of the entries before the newest compaction's boundary, the ones it kept alone lead on, after its summary.
    """
    if end.entry is None:
        return frozenset()
    return frozenset(entry["uuid"] for entry in walk_back(_linked_after_compaction(transcript), end.entry))


def read_cut_rows(transcript: Transcript) -> frozenset[str]:
    """The uuids of the rows the cuts in ``transcript`` dropped.

    A cut drops the rows of the file from the entry its record names as the first dropped up to the record.
    A record that names no entry before it dropped nothing.
    """
    dropped: set[str] = set()
    at_entry: dict[str, int] = {}
    for at, entry in enumerate(transcript.entries):
        match entry:
            case {"type": record_type, "cutUuid": str(first_dropped)} if (
                record_type == _RECORD_TYPE and first_dropped in at_entry
            ):
                rows = transcript.entries[at_entry[first_dropped] : at]
                dropped.update(row["uuid"] for row in rows if isinstance(row.get("uuid"), str))
            case {"uuid": str(uuid)}:
                at_entry[uuid] = at
    return frozenset(dropped)


def append_cut_record(transcript_file: Path, *, conversation_id: str, point: str | None, cut_entry: str) -> None:
    """Append the record that cuts the conversation at ``point``, ``None`` the empty conversation.

    The record is the one Claude Code's own rewind writes, in the form it writes it: ``cut_entry``, the entry
    of the first message dropped, keeps that message out of the load where it was taken in during a turn.

    It is one write that begins with a newline, whatever the file's last byte is, so the record stands on a
    line of its own behind a last line cut short or without its newline.

    Raises:
        OSError: the file could not be opened, or the write was cut short.
    """
    record = {
        "type": _RECORD_TYPE,
        "leafUuid": point,
        "explicit": True,
        "rewound": True,
        "cutUuid": cut_entry,
        "sessionId": conversation_id,
    }
    line = f"\n{json.dumps(record, ensure_ascii=False, separators=(',', ':'))}\n".encode()
    file = os.open(transcript_file, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666)
    try:
        written = os.write(file, line)
    finally:
        os.close(file)
    if written != len(line):
        raise OSError(f"{written} of the record's {len(line)} bytes were appended to {transcript_file}")


def _is_stored_row(entry: Entry) -> bool:
    match entry:
        case {"isSidechain": True} | {"type": "system", "subtype": "file_snapshot"}:
            return False
        case {"type": "attachment", "attachment": {"type": "fork_briefing"}}:
            return False
    return entry.get("type") in _STORED_TYPES and isinstance(entry.get("uuid"), str)


def _linked_after_compaction(transcript: Transcript) -> Mapping[str, Entry]:
    """The linked entries as the newest compaction leaves them: of the ones before its boundary, those it kept.

    The kept rows lead, in the order the boundary lists them, from its summary to the rows after it.
    """
    entries = transcript.entries
    newest = next((at for at in reversed(range(len(entries))) if is_compact_boundary(entries[at])), None)
    if newest is None:
        return transcript.linked
    kept_rows = entries[newest].get("compactMetadata", {}).get("preservedMessages", {})
    kept: list[str] = kept_rows.get("uuids", [])
    summary = kept_rows.get("anchorUuid")
    dropped = {entry.get("uuid") for entry in entries[:newest]}.difference(kept)
    linked = {uuid: entry for uuid, entry in transcript.linked.items() if uuid not in dropped}
    if kept and isinstance(summary, str):
        after_summary = {uuid: kept[-1] for uuid, entry in linked.items() if entry.get("parentUuid") == summary}
        parents = after_summary | dict(zip(kept, [summary, *kept[:-1]], strict=True))
        linked |= {uuid: {**linked[uuid], "parentUuid": parent} for uuid, parent in parents.items() if uuid in linked}
    return linked
