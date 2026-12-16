"""The transcript's reader: the entries, a turn's entry in each shape, the point before it."""

from __future__ import annotations

from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.transcript import Transcript, read_transcript, transcript_path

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
    return transcript.point_before(entry)


# --- The file -------------------------------------------------------------------------------


def test_the_path_is_the_projects_directory_under_the_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", "/home/someone")
    assert transcript_path(Path("/a_workspace"), MESSAGE) == Path(
        f"/home/someone/.claude/projects/-a-workspace/{MESSAGE}.jsonl"
    )


def test_an_absent_file_reads_as_no_entries(workspace: Path) -> None:
    assert read_transcript(workspace, MESSAGE) == Transcript(())


def test_no_conversation_reads_as_no_entries(workspace: Path) -> None:
    assert read_transcript(workspace, None) == Transcript(())


def test_an_empty_file_reads_as_no_entries(workspace: Path, script: ScriptedTranscript) -> None:
    script.path.parent.mkdir(parents=True)
    script.path.touch()
    assert read(workspace, script) == Transcript(())


def test_a_file_that_cannot_be_read_raises(workspace: Path, script: ScriptedTranscript) -> None:
    script.path.mkdir(parents=True)
    with pytest.raises(IsADirectoryError):
        read(workspace, script)


def test_a_line_that_is_not_utf8_raises(workspace: Path, script: ScriptedTranscript) -> None:
    script.user("one")
    with script.path.open("ab") as file:
        file.write(b"\xff\n")
    with pytest.raises(UnicodeDecodeError):
        read(workspace, script)


@pytest.mark.parametrize("sealed", [False, True], ids=["last", "sealed"])
def test_a_line_torn_inside_a_character_fails_the_read(
    workspace: Path, script: ScriptedTranscript, sealed: bool
) -> None:
    script.user("one \N{EM DASH}")
    with script.path.open("ab") as file:
        file.write('{"type":"user","message":"a \N{EM DASH}'.encode()[:-1])
    if sealed:
        script.line("")
        script.assistant("two")
    with pytest.raises(UnicodeDecodeError):
        read(workspace, script)


def test_a_torn_or_corrupt_line_is_skipped(workspace: Path, script: ScriptedTranscript) -> None:
    script.user("one", uuid=MESSAGE)
    for text in ("", "not json", "[1]", '"a string"'):
        script.line(text)
    reply = script.assistant("reply")
    with script.path.open("a", encoding="utf-8") as file:
        file.write('{"type":"user","uuid":"to')

    transcript = read(workspace, script)

    assert [entry["uuid"] for entry in transcript.entries] == [MESSAGE, reply]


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

    assert point_of(read(workspace, script), MESSAGE) == before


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
    assert transcript.point_before(entry) == before


def test_the_first_message_has_the_empty_point(workspace: Path, script: ScriptedTranscript) -> None:
    script.user("one", uuid=MESSAGE)
    assert point_of(read(workspace, script), MESSAGE) is None


@pytest.mark.parametrize("dropped_rows", [False, True])
def test_a_hooks_attachment_before_the_first_message_is_the_empty_point(
    workspace: Path, script: ScriptedTranscript, dropped_rows: bool
) -> None:
    if dropped_rows:
        script.user("a dropped turn")
        script.assistant("reply")
        script.record(None, explicit=True, rewound=True)
        script.last = None
    script.attachment("hook_additional_context")
    script.user("one", uuid=MESSAGE)
    assert point_of(read(workspace, script), MESSAGE) is None


def test_the_first_message_after_a_clear_has_the_clears_row_as_its_point(
    workspace: Path, script: ScriptedTranscript
) -> None:
    script.user("before the clear")
    script.last = None
    script.user("<local-command-caveat>", uuid=None)
    script.user("<command-name>/clear</command-name>")
    clear = script.entry("system", subtype="local_command")
    script.user("one", uuid=MESSAGE)
    assert point_of(read(workspace, script), MESSAGE) == clear


def test_a_point_the_file_does_not_hold_is_the_point(workspace: Path, script: ScriptedTranscript) -> None:
    script.last = "a parent no line holds"
    script.user("one", uuid=MESSAGE)
    assert point_of(read(workspace, script), MESSAGE) == "a parent no line holds"


def test_a_message_no_entry_holds_has_no_entry(workspace: Path, script: ScriptedTranscript) -> None:
    script.user("one")
    script.entry("assistant", uuid=MESSAGE, message={"role": "assistant", "content": []})
    script.attachment("other", source_uuid=MESSAGE)
    script.entry("attachment", attachment=None)
    assert read(workspace, script).turn_entry(MESSAGE) is None
