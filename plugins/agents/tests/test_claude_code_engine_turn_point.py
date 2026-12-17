"""The point before a turn: where it stands, the chain it is checked on, and each text that says there is none."""

from __future__ import annotations

from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.transcript import Transcript, read_transcript
from tai42_agents.claude_code.engine.turn_point import NoTurnPointError, TurnPoint, find_turn_point

from ._claude_transcript_fake import ScriptedTranscript
from ._session_home import enter_session_home

MESSAGE = "11111111-1111-4111-8111-111111111111"
NO_LINE = (
    "turn 3 has no point in the engine's conversation: the conversation was cleared since, or Claude Code showed the "
    "kind no message of it; name another turn"
)
NO_ENTRY = "the transcript holds no message of turn 3"
BY_A_COMPACTION = (
    "turn 3 has no point in the conversation Claude Code resumes: it is before a compaction, which keeps only its "
    "summary and the last messages before it; name another turn"
)
BY_A_CUT = "turn 3 has no point in the conversation Claude Code resumes: a rewind dropped it; name another turn"
CUT_TURN = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    enter_session_home(tmp_path / "home", monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


@pytest.fixture
def script(workspace: Path) -> ScriptedTranscript:
    return ScriptedTranscript(workspace)


def point_of(workspace: Path, script: ScriptedTranscript, message: str | None = MESSAGE) -> TurnPoint:
    return find_turn_point(3, message, read_transcript(workspace, script.conversation_id))


def refusal_of(workspace: Path, script: ScriptedTranscript, message: str | None = MESSAGE) -> str:
    with pytest.raises(NoTurnPointError) as refusal:
        point_of(workspace, script, message)
    return str(refusal.value)


def test_the_point_is_the_entry_before_the_turns_row(workspace: Path, script: ScriptedTranscript) -> None:
    script.user("one")
    before = script.assistant("reply")
    script.user("three", uuid=MESSAGE)
    assert point_of(workspace, script) == TurnPoint(MESSAGE, MESSAGE, before)


def test_a_folded_turns_entry_is_its_attachment(workspace: Path, script: ScriptedTranscript) -> None:
    script.user("one")
    before = script.assistant("working")
    attachment = script.queued_command("three", source_uuid=MESSAGE)
    assert point_of(workspace, script) == TurnPoint(MESSAGE, attachment, before)


def test_nothing_before_the_turn_is_the_empty_point(workspace: Path, script: ScriptedTranscript) -> None:
    script.user("three", uuid=MESSAGE)
    assert point_of(workspace, script) == TurnPoint(MESSAGE, MESSAGE, None)


def test_the_first_of_two_prompts_folded_into_one_tool_round_is_the_seconds_point(
    workspace: Path, script: ScriptedTranscript
) -> None:
    script.user("one")
    tool_result = script.assistant("a tool's round")
    first = script.queued_command("two", source_uuid="the-first")
    second = script.queued_command("three", source_uuid=MESSAGE)
    script.record(tool_result)
    assert point_of(workspace, script) == TurnPoint(MESSAGE, second, first)


def test_a_turn_run_under_a_cut_has_its_point_on_the_chain(workspace: Path, script: ScriptedTranscript) -> None:
    script.user("one")
    point = script.assistant("reply")
    script.user("dropped")
    script.record(point, explicit=True, rewound=True)
    script.last = point
    script.user("three", uuid=MESSAGE)
    script.assistant("reply")
    assert point_of(workspace, script) == TurnPoint(MESSAGE, MESSAGE, point)


@pytest.mark.parametrize("end_listed", [False, True], ids=["end after the boundary", "end the list names"])
def test_a_point_a_compaction_kept_is_on_the_chain(
    workspace: Path, script: ScriptedTranscript, end_listed: bool
) -> None:
    script.user("one")
    kept = script.assistant("reply")
    script.user("three", uuid=MESSAGE)
    reply = script.assistant("reply to three")
    script.compaction("what was said", kept=[kept, MESSAGE, reply])
    if end_listed:
        script.record(reply, explicit=True)
    else:
        script.user("four")
    assert point_of(workspace, script) == TurnPoint(MESSAGE, MESSAGE, kept)


@pytest.mark.parametrize("end_listed", [False, True], ids=["end after the boundary", "end the list names"])
def test_a_point_before_a_compaction_it_did_not_keep_is_refused(
    workspace: Path, script: ScriptedTranscript, end_listed: bool
) -> None:
    script.user("one")
    script.assistant("reply")
    script.user("three", uuid=MESSAGE)
    reply = script.assistant("reply to three")
    script.compaction("what was said", kept=[reply])
    if end_listed:
        script.record(reply, explicit=True)
    else:
        script.user("four")
    assert refusal_of(workspace, script) == BY_A_COMPACTION


def test_at_the_acts_record_with_a_null_leaf_every_point_that_is_an_entry_is_refused(
    workspace: Path, script: ScriptedTranscript
) -> None:
    first_turn = script.user("one")
    script.assistant("reply")
    script.user("three", uuid=MESSAGE)
    script.record(None, explicit=True, rewound=True, cutUuid=first_turn)
    assert refusal_of(workspace, script) == BY_A_CUT


@pytest.mark.parametrize("logical_parent", [None, "a message never stored"], ids=["null", "no row"])
def test_a_point_before_a_boundary_whose_logical_parent_is_no_row_is_refused_as_a_compactions(
    workspace: Path, script: ScriptedTranscript, logical_parent: str | None
) -> None:
    script.user("one")
    script.assistant("reply")
    script.user("three", uuid=MESSAGE)
    script.assistant("reply to three")
    script.compaction("what was said", logical_parent=logical_parent)
    script.user("four")
    assert refusal_of(workspace, script) == BY_A_COMPACTION


def half_cut(script: ScriptedTranscript, *, boundary_before: bool = False) -> str:
    """Turns 1 to 3, and the record of a rewind to before turn 2 with turn 3's line left standing.

    Returns where the conversation stood before turn 2.
    """
    script.user("one")
    if boundary_before:
        script.compaction("what was said")
    point = script.assistant("reply")
    script.user("two", uuid=CUT_TURN)
    script.assistant("reply to two")
    script.user("three", uuid=MESSAGE)
    script.assistant("reply to three")
    script.record(point, explicit=True, rewound=True, cutUuid=CUT_TURN)
    return point


@pytest.mark.parametrize("boundary_before", [False, True], ids=["no boundary", "a boundary before the cut"])
def test_in_the_half_cut_state_a_turn_after_the_cuts_own_is_refused_as_a_cuts(
    workspace: Path, script: ScriptedTranscript, boundary_before: bool
) -> None:
    point = half_cut(script, boundary_before=boundary_before)
    assert refusal_of(workspace, script) == BY_A_CUT
    assert point_of(workspace, script, CUT_TURN) == TurnPoint(CUT_TURN, CUT_TURN, point)


def test_a_turn_a_cut_dropped_is_refused_as_a_cuts_after_a_compaction_under_the_cut(
    workspace: Path, script: ScriptedTranscript
) -> None:
    script.last = half_cut(script)
    script.user("the engine's own")
    script.compaction("what was said")
    script.user("after it")
    assert refusal_of(workspace, script) == BY_A_CUT


def test_a_turn_with_no_line_is_refused(workspace: Path, script: ScriptedTranscript) -> None:
    script.user("three", uuid=MESSAGE)
    assert refusal_of(workspace, script, None) == NO_LINE


def test_a_turn_with_no_entry_is_refused(workspace: Path, script: ScriptedTranscript) -> None:
    script.user("one")
    assert refusal_of(workspace, script) == NO_ENTRY


def test_a_transcript_with_no_entry_refuses_every_turn() -> None:
    with pytest.raises(NoTurnPointError, match=f"^{NO_ENTRY}$"):
        find_turn_point(3, MESSAGE, Transcript(()))
