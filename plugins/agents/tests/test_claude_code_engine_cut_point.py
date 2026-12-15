"""Where a standing cut leaves the conversation's end: none, empty, unspent, spent, and of a message never written."""

from __future__ import annotations

from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.cut_point import (
    AsItStands,
    Cleared,
    ConversationEnd,
    EndsAt,
    read_conversation_end,
)
from tai42_agents.claude_code.engine.transcript import read_transcript
from tai42_agents.claude_code.engine.turns_ledger import Cut

from ._claude_transcript_fake import ScriptedTranscript
from ._session_home import enter_session_home


@pytest.fixture
def script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ScriptedTranscript:
    enter_session_home(tmp_path, monkeypatch)
    return ScriptedTranscript(tmp_path)


def end_of(workspace: Path, script: ScriptedTranscript, cut: Cut | None) -> ConversationEnd:
    return read_conversation_end(cut, read_transcript(workspace, script.conversation_id))


def test_no_cut_leaves_the_conversation_as_it_stands(tmp_path: Path, script: ScriptedTranscript) -> None:
    script.user("one")
    assert end_of(tmp_path, script, None) == AsItStands(is_cut_spent=False)


def test_a_cut_to_nothing_clears_the_conversation(tmp_path: Path, script: ScriptedTranscript) -> None:
    script.user("one")
    assert end_of(tmp_path, script, Cut(None)) == Cleared()


def test_an_unspent_cut_ends_it_at_the_entry_before_the_dropped_message(
    tmp_path: Path, script: ScriptedTranscript
) -> None:
    script.user("one")
    kept = script.assistant("reply")
    dropped = script.user("two")
    script.assistant("reply")
    assert end_of(tmp_path, script, Cut(dropped)) == EndsAt(kept)


def test_a_message_written_on_from_the_cut_spends_it(tmp_path: Path, script: ScriptedTranscript) -> None:
    script.user("one")
    kept = script.assistant("reply")
    dropped = script.user("two")
    script.assistant("reply")
    script.last = kept
    script.user("two again")
    assert end_of(tmp_path, script, Cut(dropped)) == AsItStands(is_cut_spent=True)


def test_an_unspent_cut_of_the_first_message_clears_the_conversation(
    tmp_path: Path, script: ScriptedTranscript
) -> None:
    dropped = script.user("one")
    assert end_of(tmp_path, script, Cut(dropped)) == Cleared()


def test_a_cut_of_a_message_the_transcript_does_not_hold_sets_no_end(
    tmp_path: Path, script: ScriptedTranscript
) -> None:
    script.user("one")
    assert end_of(tmp_path, script, Cut("another")) == AsItStands(is_cut_spent=False)
