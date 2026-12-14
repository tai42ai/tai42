"""Where a cut leaves the conversation: unspent, spent, and with no entry of the message it dropped."""

from __future__ import annotations

from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.cut_point import CutPoint, find_cut_point
from tai42_agents.claude_code.engine.transcript import read_transcript

from ._claude_transcript_fake import ScriptedTranscript


@pytest.fixture
def script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ScriptedTranscript:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return ScriptedTranscript(tmp_path)


def found(workspace: Path, script: ScriptedTranscript, dropped: str) -> CutPoint | None:
    return find_cut_point(dropped, read_transcript(workspace, script.conversation_id))


def test_an_unspent_cut_is_at_the_entry_before_the_dropped_message(tmp_path: Path, script: ScriptedTranscript) -> None:
    script.user("one")
    kept = script.assistant("reply")
    dropped = script.user("two")
    script.assistant("reply")
    assert found(tmp_path, script, dropped) == CutPoint(is_spent=False, entry=kept)


def test_a_message_written_on_from_the_cut_spends_it(tmp_path: Path, script: ScriptedTranscript) -> None:
    script.user("one")
    kept = script.assistant("reply")
    dropped = script.user("two")
    script.assistant("reply")
    script.last = kept
    script.user("two again")
    assert found(tmp_path, script, dropped) == CutPoint(is_spent=True, entry=kept)


def test_a_cut_of_the_first_message_is_at_no_entry(tmp_path: Path, script: ScriptedTranscript) -> None:
    dropped = script.user("one")
    assert found(tmp_path, script, dropped) == CutPoint(is_spent=False, entry=None)


def test_a_message_the_transcript_does_not_hold_has_no_cut_point(tmp_path: Path, script: ScriptedTranscript) -> None:
    script.user("one")
    assert found(tmp_path, script, "another") is None
