"""The shell command that waits for Claude Code to queue a prompt: it runs until a transcript records the prompt
queued, and no other line ends it."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tai42_e2e.claude_code_queue import waits_until_queued

pytestmark = pytest.mark.needs("no-stack")

#: Long enough for the command to have read the transcript more than once.
_WAITED_SECONDS = 0.5


def _line(operation: str, content: str) -> str:
    """The line as Claude Code writes it: compact, every character past ASCII as it is."""
    entry = {"type": "queue-operation", "operation": operation, "timestamp": "t", "sessionId": "s", "content": content}
    return json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n"


def _assert_still_waiting(waiting: subprocess.Popen[bytes]) -> None:
    with pytest.raises(subprocess.TimeoutExpired):
        waiting.wait(timeout=_WAITED_SECONDS)


def _started(projects: Path, prompt: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(["bash", "-c", waits_until_queued(projects, prompt)])


def test_it_runs_until_a_transcript_records_the_prompt_queued(tmp_path: Path) -> None:
    transcript = tmp_path / "project" / "conversation.jsonl"
    transcript.parent.mkdir()
    transcript.write_text(_line("enqueue", "one") + _line("remove", 'say "two"'), encoding="utf-8")
    waiting = _started(tmp_path, 'say "two"')
    try:
        _assert_still_waiting(waiting)
        with transcript.open("a", encoding="utf-8") as appended:
            appended.write(_line("enqueue", 'say "two"'))
        assert waiting.wait(timeout=10) == 0
    finally:
        waiting.kill()


def test_it_ends_on_a_prompt_past_ascii_queued(tmp_path: Path) -> None:
    transcript = tmp_path / "project" / "conversation.jsonl"
    transcript.parent.mkdir()
    transcript.write_text(_line("enqueue", "café — 二"), encoding="utf-8")
    waiting = _started(tmp_path, "café — 二")
    try:
        assert waiting.wait(timeout=10) == 0
    finally:
        waiting.kill()
        waiting.wait(timeout=10)


def test_it_runs_while_there_is_no_transcript(tmp_path: Path) -> None:
    waiting = _started(tmp_path / "projects", "two")
    try:
        _assert_still_waiting(waiting)
    finally:
        waiting.kill()
        waiting.wait(timeout=10)
