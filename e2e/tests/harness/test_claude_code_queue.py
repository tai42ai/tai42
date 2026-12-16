"""The count of the prompts Claude Code recorded queued: each ``enqueue`` line of every transcript, no other line, and
no last line it is still writing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tai42_e2e.claude_code_queue import queued_count

pytestmark = pytest.mark.needs("no-stack")


def _line(operation: str, **fields: str) -> str:
    """The line as Claude Code writes it: compact, every character past ASCII as it is."""
    entry = {"type": "queue-operation", "operation": operation, "timestamp": "t", "sessionId": "s", **fields}
    return json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n"


def test_it_counts_each_enqueue_line_of_every_transcript(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "one.jsonl").write_text(
        _line("enqueue") + _line("dequeue") + _line("enqueue", content="café — 二") + "\n", encoding="utf-8"
    )
    (tmp_path / "b" / "two.jsonl").write_text(_line("enqueue") + _line("remove"), encoding="utf-8")
    assert queued_count(tmp_path) == 3


def test_it_leaves_out_a_last_line_still_being_written(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "one.jsonl").write_text(_line("enqueue") + _line("enqueue")[:20], encoding="utf-8")
    assert queued_count(tmp_path) == 1


def test_it_counts_none_where_there_is_no_transcript(tmp_path: Path) -> None:
    assert queued_count(tmp_path / "projects") == 0
