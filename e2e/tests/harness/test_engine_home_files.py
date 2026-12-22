"""The transcripts Claude Code keeps beside a ``claude_code`` engine's home, as a case finds them: every one in a
project's folder, and the one of a conversation, a conversation with no one transcript refused with what was found."""

from __future__ import annotations

from pathlib import Path

import pytest

from tai42_e2e.engine_home_files import conversation_transcript, engine_home_in, transcripts

pytestmark = pytest.mark.needs("no-stack")


def _kept(home: Path, project: str, name: str) -> Path:
    """A transcript ``name`` Claude Code keeps in the folder of ``project`` beside the engine's ``home``."""
    path = home.parent / ".claude" / "projects" / project / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    return path


def test_every_transcript_in_a_project_s_folder_is_found_in_order_and_none_where_there_is_none(
    tmp_path: Path,
) -> None:
    home = engine_home_in(tmp_path)
    assert transcripts(home) == []
    two = _kept(home, "b", "two.jsonl")
    one = _kept(home, "a", "one.jsonl")
    (home.parent / ".claude" / "projects" / "loose.jsonl").write_text("", encoding="utf-8")
    assert transcripts(home) == [one, two]


def test_the_one_transcript_of_a_conversation_is_found(tmp_path: Path) -> None:
    home = engine_home_in(tmp_path)
    found = _kept(home, "a", "abc.jsonl")
    _kept(home, "a", "other.jsonl")
    assert conversation_transcript(home, "abc") == found


def test_a_conversation_with_no_one_transcript_is_refused_naming_it_and_the_transcripts_kept(tmp_path: Path) -> None:
    home = engine_home_in(tmp_path)
    other = _kept(home, "a", "other.jsonl")
    with pytest.raises(ValueError, match="0 transcripts of the conversation abc") as refused:
        conversation_transcript(home, "abc")
    assert str(other) in str(refused.value)
    _kept(home, "a", "abc.jsonl")
    _kept(home, "b", "abc.jsonl")
    with pytest.raises(ValueError, match="2 transcripts of the conversation abc"):
        conversation_transcript(home, "abc")
