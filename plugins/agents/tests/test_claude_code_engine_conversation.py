"""The conversation: its stored id, what each connect goes on from, the reset, a refused resume."""

from __future__ import annotations

from pathlib import Path
from typing import NoReturn

import pytest
from claude_agent_sdk import ProcessError, ResultError

from tai42_agents.claude_code.engine.conversation import ResumeRefused
from tai42_agents.claude_code.engine.protocol import FrameError

from . import _claude_sdk_frames as frames
from ._claude_conversation_home import ConversationHome, Files

REFUSAL = "No conversation found with session ID: an-id"
REFUSED = FrameError(code="resume_failed", message=f"Claude Code returned an error result: {REFUSAL} (exit code: 1)")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ConversationHome:
    return ConversationHome(tmp_path, monkeypatch)


def never_reported(error: FrameError) -> NoReturn:
    raise AssertionError(f"reported: {error}")


# --- The stored id --------------------------------------------------------------------------


def test_the_id_is_stored_at_the_init_and_no_sooner(home: ConversationHome) -> None:
    point, files = home.connect(frames.state_changed("running"), frames.init())

    assert point.transcript.entries == ()
    assert files == [{}, {"sdk-session-id": [home.claude.session_id]}]
    assert home.conversation.stored_id() == home.claude.session_id


def test_a_resumed_connects_init_writes_nothing(home: ConversationHome) -> None:
    stored = home.store_scripted_id()
    home.script.user("one")
    path = home.engine_home / "sdk-session-id"
    before = path.stat()

    point, _ = home.connect(frames.init())

    assert home.connects() == [stored]
    assert [entry["type"] for entry in point.transcript.entries] == ["user"]
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_a_file_that_holds_no_id_raises(home: ConversationHome) -> None:
    home.hold("sdk-session-id", "")
    with pytest.raises(ValueError, match="holds no conversation id") as raised:
        home.conversation.stored_id()
    assert str(raised.value) == f"{home.engine_home / 'sdk-session-id'} holds no conversation id"


def test_the_transcript_is_the_stored_conversations(home: ConversationHome) -> None:
    message = home.script.user("one")
    assert home.conversation.transcript().entries == ()
    home.store_scripted_id()
    assert [entry["uuid"] for entry in home.conversation.transcript().entries] == [message]


# --- The reset ------------------------------------------------------------------------------


def test_a_reset_ends_the_conversation_and_the_next_init_names_the_new_one(home: ConversationHome) -> None:
    cleared = home.store_scripted_id()
    home.run_turn(1)
    home.record.begin(2, files_restored=True)

    _, files = home.connect(
        frames.conversation_reset("not-the-new-id"),
        # It still carries the cleared conversation's id.
        {"type": "system", "subtype": "background_tasks_changed", "session_id": cleared},
        frames.init() | {"session_id": "the-new-id"},
    )

    assert files == [{"turns": []}, {"turns": []}, {"turns": [], "sdk-session-id": ["the-new-id"]}]


def test_an_engine_that_ends_after_a_reset_begins_a_new_conversation(home: ConversationHome) -> None:
    stored = home.store_scripted_id()
    home.connect(frames.conversation_reset("not-the-new-id"))

    home.next_life()
    home.connect()

    assert home.connects() == [stored, None]


def test_an_engine_that_ends_within_a_reset_answers_no_unfinished_rewind_as_done(
    home: ConversationHome, monkeypatch: pytest.MonkeyPatch
) -> None:
    home.store_scripted_id()
    home.run_turn(1)
    home.record.begin(1, files_restored=True)

    def die() -> NoReturn:
        raise SystemExit

    monkeypatch.setattr(home.turns, "empty", die)
    with pytest.raises(SystemExit):
        home.connect(frames.conversation_reset("not-the-new-id"))

    assert list(home.files()) == ["turns"]


# --- The cut -------------------------------------------------------------------------------


def test_a_cut_appends_the_record_that_cuts_the_conversation_at_its_point(home: ConversationHome) -> None:
    stored = home.store_scripted_id()
    _, point = home.run_turn(1)
    second, _ = home.run_turn(2)
    before = home.script.path.read_text(encoding="utf-8")

    home.conversation.cut(point, second)

    record = home.script.path.read_text(encoding="utf-8").removeprefix(before)
    assert record == (
        f'\n{{"type":"last-prompt","leafUuid":"{point}","explicit":true,"rewound":true,"cutUuid":"{second}",'
        f'"sessionId":"{stored}"}}\n'
    )


def test_a_cut_with_no_stored_conversation_raises(home: ConversationHome) -> None:
    with pytest.raises(ValueError, match="names no conversation to cut") as raised:
        home.conversation.cut(None, "an-entry")
    assert str(raised.value) == f"{home.engine_home / 'sdk-session-id'} names no conversation to cut"


@pytest.mark.parametrize("to_empty", [False, True], ids=["at a point", "at the empty point"])
def test_every_connect_after_a_cut_is_a_plain_resume_and_moves_nothing(home: ConversationHome, to_empty: bool) -> None:
    stored = home.store_scripted_id()
    first, point = home.run_turn(1)
    second, _ = home.run_turn(2)
    if to_empty:
        home.conversation.cut(None, first)
        home.turns.cut_before(1)
    else:
        home.conversation.cut(point, second)
        home.turns.cut_before(2)
    before = (home.files(), home.script.path.read_bytes())

    for _ in range(2):
        home.connect()

    assert home.connects() == [stored, stored]
    assert (home.files(), home.script.path.read_bytes()) == before


def test_a_connect_after_a_turn_under_a_cut_is_a_plain_resume(home: ConversationHome) -> None:
    stored = home.store_scripted_id()
    home.run_turn(1)
    second, _ = home.run_turn(2)
    home.conversation.cut(None, second)
    home.turns.cut_before(1)
    home.script.last = None
    home.run_turn(1)

    home.connect()

    assert home.connects() == [stored]


# --- A refused resume -----------------------------------------------------------------------


def test_a_resume_refused_in_a_turn_is_reported_and_a_new_conversation_begun(home: ConversationHome) -> None:
    stored = home.store_scripted_id()
    home.hold("turns", "1 a", "2 b")
    home.record.begin(3, files_restored=True)
    before = home.files()
    home.claude.refuse_connect(REFUSAL)
    reported: list[tuple[FrameError, Files]] = []

    _, files = home.connect_in_turn(
        lambda error: reported.append((error, home.files())), frames.state_changed("running"), frames.init()
    )

    assert reported == [(REFUSED, before)]
    assert home.connects() == [stored, None]
    assert files == [{"turns": []}, {"turns": [], "sdk-session-id": [home.claude.session_id]}]
    assert home.claude.session_id != stored


def test_a_report_that_fails_leaves_the_conversation(home: ConversationHome) -> None:
    home.store_scripted_id()
    home.hold("turns", "1 a")
    before = home.files()
    home.claude.refuse_connect(REFUSAL)

    def fail(error: FrameError) -> NoReturn:
        raise OSError("the report failed")

    with pytest.raises(OSError, match=r"^the report failed$"):
        home.connect_in_turn(fail)
    assert home.files() == before
    assert len(home.connects()) == 1


def test_a_connect_in_a_turn_that_is_not_refused_reports_nothing(home: ConversationHome) -> None:
    stored = home.store_scripted_id()
    home.connect_in_turn(never_reported)
    assert home.connects() == [stored]


@pytest.mark.parametrize("text", [REFUSAL, "No message found with message.uuid of: a-uuid"])
def test_a_resume_refused_between_turns_raises_and_leaves_the_files(home: ConversationHome, text: str) -> None:
    home.store_scripted_id()
    home.hold("turns", "1 a")
    home.record.begin(2, files_restored=False)
    before = home.files()
    home.claude.refuse_connect(text)

    with pytest.raises(ResumeRefused) as refused:
        home.connect()

    assert refused.value.error == FrameError(
        code="resume_failed", message=f"Claude Code returned an error result: {text} (exit code: 1)"
    )
    assert str(refused.value) == refused.value.error.message
    assert home.files() == before
    assert len(home.connects()) == 1


def test_a_connect_that_fails_otherwise_is_no_refusal(home: ConversationHome) -> None:
    home.store_scripted_id()
    home.hold("turns", "1 a")
    before = home.files()
    home.claude.refuse_connect(ProcessError("the process died", exit_code=1))

    with pytest.raises(ProcessError, match="the process died"):
        home.connect_in_turn(never_reported)

    assert home.files() == before
    assert len(home.connects()) == 1


def test_an_error_result_where_nothing_was_resumed_is_no_refusal(home: ConversationHome) -> None:
    home.claude.refuse_connect("another error")
    with pytest.raises(ResultError, match="another error"):
        home.connect_in_turn(never_reported)
    assert len(home.connects()) == 1
