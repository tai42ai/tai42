"""Claude Code's queue of prompts, as a case reads it from outside: a prompt sent while a turn runs is queued, and
Claude Code folds it into that turn at the turn's next tool round.

Claude Code records each prompt it queues as a line of its conversation's transcript, ``{"type":
"queue-operation", "operation": "enqueue", …, "content": <the prompt>}``, compact, each character past ASCII as it
is. A tool call of the turn in flight that runs
:func:`waits_until_queued` ends only once that line is written, so the prompt is folded at the round after it.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path

_ENQUEUED = '"operation":"enqueue"'


def waits_until_queued(projects: Path, prompt: str) -> str:
    """A shell command that ends once a transcript under ``projects``, Claude Code's projects folder, records
    ``prompt`` queued."""
    content = f'"content":{json.dumps(prompt, ensure_ascii=False)}'
    transcripts = f"{shlex.quote(str(projects))}/*/*.jsonl"
    found = f"grep -hsF {shlex.quote(_ENQUEUED)} {transcripts} | grep -qF {shlex.quote(content)}"
    return f"until {found}; do sleep 0.1; done"
