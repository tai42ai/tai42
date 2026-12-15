"""The transcript's reader: the entries, a turn's entry in each shape, the point before it, the chain."""

from __future__ import annotations

from pathlib import Path

import pytest
from claude_agent_sdk import get_session_messages

from tai42_agents.claude_code.engine import transcript as transcript_module
from tai42_agents.claude_code.engine.transcript import Transcript, point_before, read_transcript, transcript_path

from ._claude_transcript_fake import ScriptedTranscript
from ._session_home import enter_session_home

MESSAGE = "11111111-1111-4111-8111-111111111111"


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A workspace beside the process's own home, where the SDK's reader looks."""
    enter_session_home(tmp_path / "home", monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


@pytest.fixture
def script(workspace: Path) -> ScriptedTranscript:
    return ScriptedTranscript(workspace)


def read(workspace: Path, script: ScriptedTranscript) -> Transcript:
    return read_transcript(workspace, script.conversation_id)


def point_of(transcript: Transcript, message: str) -> str | None:
    entry = transcript.turn_entry(message)
    assert entry is not None
    return point_before(entry)


# --- The file -------------------------------------------------------------------------------


def test_the_path_is_the_projects_directory_under_the_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", "/home/someone")
    assert transcript_path(Path("/a_workspace"), MESSAGE) == Path(
        f"/home/someone/.claude/projects/-a-workspace/{MESSAGE}.jsonl"
    )


def test_an_absent_file_reads_as_no_entries(workspace: Path) -> None:
    assert read_transcript(workspace, MESSAGE) == Transcript((), frozenset())


def test_no_conversation_reads_as_no_entries(workspace: Path) -> None:
    assert read_transcript(workspace, None) == Transcript((), frozenset())


def test_an_empty_file_reads_as_no_entries(workspace: Path, script: ScriptedTranscript) -> None:
    script.path.parent.mkdir(parents=True)
    script.path.touch()
    assert read(workspace, script) == Transcript((), frozenset())


def test_a_file_that_cannot_be_read_raises(workspace: Path, script: ScriptedTranscript) -> None:
    script.path.mkdir(parents=True)
    with pytest.raises(IsADirectoryError):
        read(workspace, script)


def test_a_line_that_is_not_utf8_raises_from_the_sdks_read(workspace: Path, script: ScriptedTranscript) -> None:
    script.user("one")
    with script.path.open("ab") as file:
        file.write(b"\xff\n")
    with pytest.raises(UnicodeDecodeError):
        read(workspace, script)


def test_a_line_torn_inside_a_character_is_skipped(script: ScriptedTranscript) -> None:
    torn = '{"type":"user","message":"a \N{EM DASH}'.encode()[:-1]
    first = script.user("one \N{EM DASH}")
    with script.path.open("ab") as file:
        file.write(torn + b"\n")
    last = script.assistant("two")
    with script.path.open("ab") as file:
        file.write(torn)

    entries = transcript_module._read_entries(script.path)

    assert [entry["uuid"] for entry in entries] == [first, last]


def test_a_torn_or_corrupt_line_is_skipped(workspace: Path, script: ScriptedTranscript) -> None:
    script.user("one", uuid=MESSAGE)
    for text in ("", "not json", "[1]", '"a string"'):
        script.line(text)
    reply = script.assistant("reply")
    with script.path.open("a", encoding="utf-8") as file:
        file.write('{"type":"user","uuid":"to')

    transcript = read(workspace, script)

    assert [entry["uuid"] for entry in transcript.entries] == [MESSAGE, reply]
    assert transcript.chain == {MESSAGE, reply}


def test_a_line_end_json_leaves_raw_inside_a_message_ends_no_line(workspace: Path, script: ScriptedTranscript) -> None:
    text = "one\x85two\N{LINE SEPARATOR}three\N{PARAGRAPH SEPARATOR}four"
    script.user(text, uuid=MESSAGE)
    (entry,) = read(workspace, script).entries
    assert entry["message"]["content"] == text


def test_the_entries_hold_every_type_in_the_files_order(workspace: Path, script: ScriptedTranscript) -> None:
    script.unlinked({"type": "cost-state", "totalCostUSD": 1.5})
    script.user("one")
    script.unlinked({"type": "cost-state", "totalCostUSD": 2.5})

    transcript = read(workspace, script)

    assert [entry["type"] for entry in transcript.entries] == ["cost-state", "user", "cost-state"]
    assert [entry.get("totalCostUSD") for entry in transcript.entries] == [1.5, None, 2.5]


# --- A turn's entry and the point before it -------------------------------------------------


@pytest.mark.parametrize("kind", ["assistant", "attachment", "system", "progress"])
def test_the_point_of_a_user_row_is_the_entry_before_it_of_any_type(
    workspace: Path, script: ScriptedTranscript, kind: str
) -> None:
    script.user("one")
    script.assistant("reply")
    before = script.entry(kind)
    script.user("two", uuid=MESSAGE)
    script.assistant("reply")

    transcript = read(workspace, script)

    assert point_of(transcript, MESSAGE) == before
    assert before in transcript.chain


def test_the_point_of_a_message_taken_in_during_a_turn_is_before_its_attachment(
    workspace: Path, script: ScriptedTranscript
) -> None:
    script.user("one")
    before = script.assistant("working")
    attachment = script.queued_command("two", source_uuid=MESSAGE)
    script.assistant("both")

    transcript = read(workspace, script)

    entry = transcript.turn_entry(MESSAGE)
    assert entry is not None
    assert entry["uuid"] == attachment
    assert point_before(entry) == before
    assert {attachment, before} <= transcript.chain


def test_the_first_message_has_the_empty_point(workspace: Path, script: ScriptedTranscript) -> None:
    script.user("one", uuid=MESSAGE)
    assert point_of(read(workspace, script), MESSAGE) is None


def test_a_hooks_attachment_before_the_first_message_is_its_point(workspace: Path, script: ScriptedTranscript) -> None:
    hook = script.attachment("hook_additional_context")
    script.user("one", uuid=MESSAGE)
    assert point_of(read(workspace, script), MESSAGE) == hook


def test_a_message_no_entry_holds_has_no_entry(workspace: Path, script: ScriptedTranscript) -> None:
    script.user("one")
    script.entry("assistant", uuid=MESSAGE, message={"role": "assistant", "content": []})
    script.attachment("other", source_uuid=MESSAGE)
    script.entry("attachment", attachment=None)
    assert read(workspace, script).turn_entry(MESSAGE) is None


# --- The chain ------------------------------------------------------------------------------


def test_what_is_behind_a_compaction_is_off_the_chain(workspace: Path, script: ScriptedTranscript) -> None:
    before = [script.user("one"), script.assistant("reply"), script.user("two", uuid=MESSAGE)]
    summary = script.compaction("what was said")
    after = script.user("three")

    transcript = read(workspace, script)

    assert transcript.chain.isdisjoint(before)
    assert {summary, after} <= transcript.chain
    assert point_of(transcript, MESSAGE) not in transcript.chain


def test_what_follows_the_newest_message_is_off_the_chain(workspace: Path, script: ScriptedTranscript) -> None:
    newest = script.user("one")
    later = script.attachment("environment")
    transcript = read(workspace, script)
    assert transcript.chain == {newest}
    assert later not in transcript.chain


def test_a_branch_leaves_the_turns_it_dropped_off_the_chain(workspace: Path, script: ScriptedTranscript) -> None:
    first = script.user("one")
    point = script.assistant("reply")
    dropped = script.user("two", uuid=MESSAGE)
    script.assistant("reply")
    assert dropped in read(workspace, script).chain

    script.last = point
    prompt = script.user("instead")

    assert read(workspace, script).chain == {first, point, prompt}


def test_a_parent_the_file_does_not_hold_ends_the_chain(workspace: Path, script: ScriptedTranscript) -> None:
    script.last = "a parent no line holds"
    message = script.user("one")
    assert read(workspace, script).chain == {message}


def test_a_loop_of_parents_ends_the_chain(workspace: Path, script: ScriptedTranscript) -> None:
    first, second, newest = (f"{digit * 8}-0000-4000-8000-000000000000" for digit in "123")
    script.last = second
    script.user("one", uuid=first)
    script.user("two", uuid=second)
    script.user("three", uuid=newest)
    assert read(workspace, script).chain == {first, second, newest}


def test_an_entry_written_between_the_two_reads_is_no_break_of_the_chain(
    workspace: Path, script: ScriptedTranscript, monkeypatch: pytest.MonkeyPatch
) -> None:
    newest = script.user("one")

    def read_then_write(conversation_id: str, directory: str | None = None):
        messages = get_session_messages(conversation_id, directory)
        script.assistant("written meanwhile")
        return messages

    monkeypatch.setattr(transcript_module, "get_session_messages", read_then_write)

    transcript = read(workspace, script)

    assert len(transcript.entries) == 2
    assert transcript.chain == {newest}
