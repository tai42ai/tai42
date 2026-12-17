"""Claude Code's queue of prompts, as a case reads it from outside: a prompt sent while a turn runs is queued, and
Claude Code folds it into that turn at the turn's next tool round.

Claude Code records each prompt it queues as a line of its conversation's transcript, ``{"type":
"queue-operation", "operation": "enqueue", …}``. A prompt sent to it as input carries no text on that line, so a case
tells its prompt queued by the count of those lines.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from tai42_e2e.claude_code_transcript import transcript_entries


def queued_count(transcripts: Iterable[Path]) -> int:
    """How many prompts Claude Code's transcripts ``transcripts`` record queued."""
    return sum(
        entry.get("type") == "queue-operation" and entry.get("operation") == "enqueue"
        for transcript in transcripts
        for entry in transcript_entries(transcript)
    )
