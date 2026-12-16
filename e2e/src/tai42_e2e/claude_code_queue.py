"""Claude Code's queue of prompts, as a case reads it from outside: a prompt sent while a turn runs is queued, and
Claude Code folds it into that turn at the turn's next tool round.

Claude Code records each prompt it queues as a line of its conversation's transcript, ``{"type":
"queue-operation", "operation": "enqueue", …}``. A prompt sent to it as input carries no text on that line, so a case
tells its prompt queued by the count of those lines.
"""

from __future__ import annotations

import json
from pathlib import Path


def queued_count(projects: Path) -> int:
    """How many prompts the transcripts under ``projects``, Claude Code's projects folder, record queued.

    A last line without its newline is one Claude Code is still writing, and is not read.
    """
    count = 0
    for transcript in projects.glob("*/*.jsonl"):
        for line in transcript.read_text(encoding="utf-8").split("\n")[:-1]:
            entry = json.loads(line) if line else {}
            count += entry.get("type") == "queue-operation" and entry.get("operation") == "enqueue"
    return count
