"""The count of the prompts sent to Claude Code as input that it recorded queued: each ``enqueue`` line of every
transcript that carries no text, and no other line."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tai42_e2e.claude_code_queue import queued_inputs

pytestmark = pytest.mark.needs("no-stack")


def _line(operation: str, **fields: str) -> str:
    """The line as Claude Code writes it: compact, every character past ASCII as it is."""
    entry = {"type": "queue-operation", "operation": operation, "timestamp": "t", "sessionId": "s", **fields}
    return json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n"


def test_it_counts_each_enqueue_line_with_no_text_of_every_transcript(tmp_path: Path) -> None:
    one = tmp_path / "one.jsonl"
    two = tmp_path / "two.jsonl"
    one.write_text(_line("enqueue") + _line("dequeue") + _line("enqueue", content="café — 二") + "\n", encoding="utf-8")
    two.write_text(_line("enqueue") + _line("remove"), encoding="utf-8")
    assert queued_inputs([one, two]) == 2
