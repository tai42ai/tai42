"""What a ``claude_code`` case reads of a conversation on an engine's home: what its transcript says, the engine's
ledger of its turns, and the engine's record of a rewind."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tai42_e2e.claude_code_transcript import transcript_entries
from tai42_e2e.engine_code import rewind_record, turns_ledger
from tai42_e2e.engine_home_files import conversation_transcript, kept_conversation, transcripts
from tai42_e2e.stack import TaiStack

from ._claude_support import content_texts, engine_home


def kept_entries(home: Path) -> list[dict[str, Any]]:
    """The entries of the conversation the engine of ``home`` goes on with, in order."""
    conversation_id = kept_conversation(home)
    assert conversation_id is not None, f"the engine of {home} goes on with no conversation"
    return transcript_entries(conversation_transcript(home, conversation_id))


def spoken(found: list[dict[str, Any]]) -> list[str]:
    """The text of each message of ``found`` a person or the model wrote, in order: no entry Claude Code keeps for
    itself, no tool's call or result."""
    return [
        text
        for entry in found
        if entry.get("type") in {"user", "assistant"} and not entry.get("isMeta")
        for text in content_texts(entry["message"]["content"])
    ]


def hook_entry(entry: dict[str, Any], event_name: str) -> bool:
    """Whether ``entry`` is what Claude Code kept of an ``event_name`` hook that ran and said something."""
    attachment = entry.get("attachment") or {}
    return entry.get("type") == "attachment" and str(attachment.get("hookName", "")).startswith(f"{event_name}:")


def conversation(home: Path) -> list[str]:
    """What each message of the conversation the engine of ``home`` goes on with says, in order."""
    return spoken(kept_entries(home))


def copied_entries(stack: TaiStack, fork: str) -> list[dict[str, Any]]:
    """The entries the fork ``fork`` was given of its source's conversation, in the file's order; none where nothing
    was given."""
    home = engine_home(stack, fork)
    conversation_id = kept_conversation(home)
    if conversation_id is None:
        kept = transcripts(home)
        assert kept == [], f"the fork {fork} goes on with no conversation, yet Claude Code keeps {kept}"
        return []
    return [entry for entry in kept_entries(home) if "forkedFrom" in entry]


def copied(stack: TaiStack, fork: str) -> list[str]:
    """What each message the fork ``fork`` was given of its source's conversation says; none where nothing was."""
    return spoken(copied_entries(stack, fork))


def ledger(home: Path) -> list[str]:
    """The lines of the engine's ledger of turns on ``home``; none where it has none."""
    return [str(line) for line in turns_ledger.TurnsLedger(home).read().lines]


def lines_below(home: Path, turn: int) -> list[str]:
    """The lines of the engine's ledger of turns on ``home`` of the turns below ``turn``: what a rewind to before
    ``turn`` leaves of it."""
    return [str(line) for line in turns_ledger.TurnsLedger(home).read().turns_before(turn)]


def first_message(home: Path, turn: int) -> str | None:
    """The uuid of the first message of the turn ``turn`` in the engine's ledger of turns on ``home``; ``None`` where
    the turn has no line."""
    return turns_ledger.TurnsLedger(home).read().first_message(turn)


def recorded_rewind(home: Path) -> rewind_record.RecordedRewind | None:
    """The engine's record of the last rewind on ``home``; ``None`` where it has none."""
    return rewind_record.RewindRecord(home).read()
