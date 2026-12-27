"""The fork: how far each copy reaches, the store it is born in, and its redaction."""

from __future__ import annotations

import asyncio
import json
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import InMemorySessionStore, SessionKey, SessionStoreEntry

from tai42_agents.claude_code.engine import fork as fork_module
from tai42_agents.claude_code.engine.conversation_files import (
    CLAUDE_CODE_DIRECTORY,
    projects_directory,
    transcript_name,
)
from tai42_agents.claude_code.engine.fork import copy_conversation
from tai42_agents.claude_code.engine.redaction import RedactionFailed, record_placed_values
from tai42_agents.claude_code.engine.turn_point import NoTurnPointError
from tai42_agents.claude_code.engine.turns_ledger import TurnsLedger

from ._claude_transcript_fake import ScriptedTranscript
from ._engine_conversation import SECRET
from ._session_home import enter_session_home

TURN_2 = "22222222-2222-4222-8222-222222222222"
TURN_3 = "33333333-3333-4333-8333-333333333333"
OWN_TURN = "44444444-4444-4444-8444-444444444444"
LATER_OWN_TURN = "55555555-5555-4555-8555-555555555555"
NO_CONVERSATION = "66666666-6666-4666-8666-666666666666"


@dataclass
class Session:
    """A session whose engine has a home, a workspace and a conversation."""

    engine_home: Path
    workspace: Path
    script: ScriptedTranscript
    turns: TurnsLedger

    @property
    def home(self) -> Path:
        return self.engine_home.parent

    @property
    def store(self) -> Path:
        return self.engine_home / "fork"

    def fork(self, turn: int | None = None) -> str:
        return self.fork_of(self.script.conversation_id, turn)

    def fork_of(self, conversation_id: str | None, turn: int | None = None) -> str:
        return asyncio.run(
            copy_conversation(
                engine_home=self.engine_home,
                workspace=self.workspace,
                conversation_id=conversation_id,
                turn=turn,
            )
        )

    def copy_of(self, line: str) -> Path:
        copy_id, _, directory = line.split(" ")
        return projects_directory(self.store) / directory / transcript_name(copy_id)

    def copied(self, turn: int | None = None) -> list[str]:
        """The source's uuid of each entry a fork copies."""
        entries = read_entries(self.copy_of(self.fork(turn)))
        return [entry["forkedFrom"]["messageUuid"] for entry in entries if "forkedFrom" in entry]

    def opening_turn(self) -> list[str]:
        """Turn 1, its two entries."""
        message = self.script.user("one")
        self.turns.record_sent_turn(1, message)
        return [message, self.script.assistant("reply")]

    def turn(self, number: int, message: str) -> list[str]:
        self.turns.record_sent_turn(number, message)
        return [self.script.user("a prompt", uuid=message), self.script.assistant("reply")]

    def own_turn(self, message: str) -> list[str]:
        self.turns.record_unopened(message)
        return [self.script.user("the engine's own", uuid=message), self.script.assistant("reply")]


def read_entries(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line]


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    engine_home = enter_session_home(tmp_path / "home", monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return Session(engine_home, workspace, ScriptedTranscript(workspace), TurnsLedger(engine_home))


# --- Before a turn --------------------------------------------------------------------------


def test_a_fork_before_a_turn_ends_at_the_entry_before_it(session: Session) -> None:
    kept = [*session.opening_turn(), session.script.attachment("prompt_snapshot")]
    session.turn(2, TURN_2)
    assert session.copied(2) == kept


def test_a_fork_before_a_message_taken_in_during_a_turn_ends_before_its_attachment(session: Session) -> None:
    kept = session.opening_turn()
    session.turns.record_sent_turn(2, TURN_2)
    session.script.queued_command("two", source_uuid=TURN_2)
    session.script.assistant("both")
    assert session.copied(2) == kept


def test_a_fork_before_the_first_message_copies_nothing(session: Session) -> None:
    session.opening_turn()
    assert session.fork(1) == ""
    assert not session.store.exists()


def test_a_fork_before_the_first_message_after_a_hooks_attachment_copies_nothing(session: Session) -> None:
    session.script.attachment("hook_additional_context")
    session.opening_turn()
    assert session.fork(1) == ""
    assert not session.store.exists()


def test_a_fork_before_a_turn_with_no_line_is_refused(session: Session) -> None:
    session.opening_turn()
    with pytest.raises(NoTurnPointError) as refusal:
        session.fork(2)
    assert str(refusal.value) == (
        "turn 2 has no point in the engine's conversation: the conversation was cleared since, or Claude Code "
        "showed the kind no message of it; name another turn"
    )


def test_a_fork_before_a_turn_the_transcript_does_not_hold_is_refused(session: Session) -> None:
    session.turns.record_sent_turn(1, TURN_2)
    with pytest.raises(NoTurnPointError) as refusal:
        session.fork(1)
    assert str(refusal.value) == "the transcript holds no message of turn 1"


def test_a_fork_before_a_turn_behind_a_compaction_is_refused(session: Session) -> None:
    session.opening_turn()
    session.turn(2, TURN_2)
    session.script.compaction("what was said")
    session.turn(3, TURN_3)
    with pytest.raises(NoTurnPointError) as refusal:
        session.fork(2)
    assert str(refusal.value) == (
        "turn 2 has no point in the conversation Claude Code resumes: it is before a compaction, which keeps only "
        "its summary and the last messages before it; name another turn"
    )


def test_a_fork_before_a_turn_a_cut_dropped_is_refused(session: Session) -> None:
    kept = session.opening_turn()
    dropped = session.turn(2, TURN_2)
    session.turn(3, TURN_3)
    cut(session, kept[-1], dropped[0])
    with pytest.raises(NoTurnPointError) as refusal:
        session.fork(3)
    assert str(refusal.value) == (
        "turn 3 has no point in the conversation Claude Code resumes: a rewind dropped it; name another turn"
    )


@pytest.mark.parametrize("is_sent", [False, True])
def test_a_fork_before_a_turn_that_took_in_the_engines_own_ends_before_that_one(
    session: Session, is_sent: bool
) -> None:
    kept = session.opening_turn()
    own = session.own_turn(OWN_TURN)
    session.turns.take_unopened(2, OWN_TURN)
    asked = [session.script.user("two", uuid=TURN_2), session.script.assistant("reply")] if is_sent else []
    assert session.copied(2) == kept
    assert session.copied() == [*kept, *own, *asked]


# --- As the conversation stands -------------------------------------------------------------


def test_a_fork_as_it_stands_copies_every_entry_but_what_is_no_message(session: Session) -> None:
    kept = [*session.opening_turn(), *session.turn(2, TURN_2)]
    session.script.unlinked({"type": "cost-state", "totalCostUSD": 1.5})
    copy = session.copy_of(session.fork())
    entries = read_entries(copy)
    assert [entry["forkedFrom"]["messageUuid"] for entry in entries[:-1]] == kept
    assert [entry["type"] for entry in entries] == ["user", "assistant", "user", "assistant", "custom-title"]


def test_a_fork_as_it_stands_ends_before_the_earliest_turn_of_the_engines_own(session: Session) -> None:
    kept = session.opening_turn()
    session.own_turn(OWN_TURN)
    session.own_turn(LATER_OWN_TURN)
    assert session.copied() == kept


def test_a_turn_of_the_engines_own_with_no_entry_is_passed_over(session: Session) -> None:
    kept = session.opening_turn()
    session.turns.record_unopened(OWN_TURN)
    assert session.copied() == kept
    session.own_turn(LATER_OWN_TURN)
    assert session.copied() == kept


def a_platform_turn(session: Session) -> list[str]:
    return session.turn(2, TURN_2)


def a_turn_of_the_engines_own(session: Session) -> list[str]:
    later = session.own_turn(LATER_OWN_TURN)
    session.turns.open_unopened(2, LATER_OWN_TURN)
    return later


def a_turn_with_no_message(session: Session) -> list[str]:
    session.turns.drop_unopened([OWN_TURN])
    return [session.script.assistant("the task ended")]


@pytest.mark.parametrize("a_later_turn", [a_platform_turn, a_turn_of_the_engines_own, a_turn_with_no_message])
def test_a_turn_of_the_engines_own_the_session_never_opened_is_copied_once_a_later_one_is(
    session: Session, a_later_turn: Callable[[Session], list[str]]
) -> None:
    kept = session.opening_turn()
    own = session.own_turn(OWN_TURN)
    assert session.copied() == kept
    later = a_later_turn(session)
    assert session.copied() == [*kept, *own, *later]


def test_a_conversation_the_engine_began_by_itself_has_nothing_to_copy(session: Session) -> None:
    session.own_turn(OWN_TURN)
    assert session.fork() == ""
    assert not session.store.exists()


def cut(session: Session, point: str | None, cut_entry: str) -> None:
    """The record a rewind appends."""
    session.script.record(point, explicit=True, rewound=True, cutUuid=cut_entry)


def test_a_fork_after_a_rewind_ends_at_its_records_leaf(session: Session) -> None:
    kept = session.opening_turn()
    dropped = session.turn(2, TURN_2)
    cut(session, kept[-1], dropped[0])
    session.script.record(dropped[-1])
    assert session.copied() == kept


def test_a_turn_of_the_engines_own_after_a_rewind_is_left_out(session: Session) -> None:
    kept = session.opening_turn()
    dropped = session.turn(2, TURN_2)
    cut(session, kept[-1], dropped[0])
    session.script.last = kept[-1]
    session.own_turn(OWN_TURN)
    assert session.copied() == kept


@pytest.mark.parametrize("under_the_cut", [None, "a turn", "a turn with a compaction"])
def test_a_turn_of_the_engines_own_a_cut_dropped_is_passed_over(session: Session, under_the_cut: str | None) -> None:
    kept = session.opening_turn()
    dropped = session.turn(2, TURN_2)
    session.own_turn(OWN_TURN)
    cut(session, kept[-1], dropped[0])
    if under_the_cut is not None:
        session.script.last = kept[-1]
        session.own_turn(LATER_OWN_TURN)
    if under_the_cut == "a turn with a compaction":
        session.script.compaction("what was said")
        session.script.assistant("reply")
    assert session.copied() == kept


@pytest.mark.parametrize("logical_parent", [None, "a message never stored"], ids=["null", "no row"])
def test_a_fork_as_it_stands_ends_before_a_turn_of_the_engines_own_a_compaction_summarised(
    session: Session, logical_parent: str | None
) -> None:
    kept = session.opening_turn()
    session.own_turn(OWN_TURN)
    session.script.compaction("what was said", logical_parent=logical_parent)
    session.script.assistant("reply")
    assert session.copied() == kept


@pytest.mark.parametrize("turn", [None, 4])
def test_a_fork_after_a_turn_under_a_rewind_leaves_out_what_the_rewind_dropped(
    session: Session, turn: int | None
) -> None:
    kept = session.opening_turn()
    dropped = session.turn(2, TURN_2)
    cut(session, kept[-1], dropped[0])
    session.script.last = kept[-1]
    instead = session.turn(3, TURN_3)
    if turn is not None:
        session.turn(turn, OWN_TURN)
    assert session.copied(turn) == [*kept, *instead]


def test_a_fork_leaves_out_a_dropped_message_taken_in_while_a_tool_ran(session: Session) -> None:
    kept = [*session.opening_turn(), session.script.assistant("a tool's call")]
    session.turns.record_sent_turn(2, TURN_2)
    dropped = session.script.queued_command("two", source_uuid=TURN_2)
    cut(session, kept[-1], dropped)
    session.script.last = kept[-1]
    instead = session.turn(3, TURN_3)
    assert session.copied() == [*kept, *instead]


@pytest.mark.parametrize("record", [False, True], ids=["no record", "claude code's own"])
def test_a_fork_with_no_record_of_a_rewind_copies_whole(session: Session, record: bool) -> None:
    kept = [*session.opening_turn(), *session.turn(2, TURN_2)]
    if record:
        session.script.record(kept[0])
    assert session.copied() == kept


def test_a_rewind_to_the_empty_conversation_leaves_nothing_to_copy(session: Session) -> None:
    first = session.opening_turn()
    cut(session, None, first[0])
    assert session.fork() == ""
    assert not session.store.exists()


@pytest.mark.parametrize("turn", [None, 1, 2])
def test_no_conversation_has_nothing_to_copy(session: Session, turn: int | None) -> None:
    session.turns.record_sent_turn(1, TURN_2)
    assert session.fork_of(None, turn) == ""
    assert not session.store.exists()


@pytest.mark.parametrize("content", [None, b""], ids=["absent", "empty"])
def test_a_transcript_without_entries_has_nothing_to_copy(session: Session, content: bytes | None) -> None:
    if content is not None:
        session.script.path.parent.mkdir(parents=True)
        session.script.path.write_bytes(content)
    assert session.fork() == ""
    assert not session.store.exists()


def test_a_transcript_the_sdk_finds_no_message_in_has_nothing_to_copy(session: Session) -> None:
    progress = session.script.entry("progress")
    session.opening_turn()
    session.script.record(progress, explicit=True)
    assert session.fork() == ""
    assert not session.store.exists()


# --- The copy -------------------------------------------------------------------------------


@pytest.mark.parametrize("turn", [None, 2])
def test_the_line_is_the_copys_id_its_size_and_its_projects_directory(session: Session, turn: int | None) -> None:
    session.opening_turn()
    session.turn(2, TURN_2)
    line = session.fork(turn)
    copy_id, size, directory = line.split(" ")
    copy = session.copy_of(line)
    assert copy_id != session.script.conversation_id
    assert int(size) == len(copy.read_bytes())
    assert directory == session.script.path.parent.name
    assert {entry["sessionId"] for entry in read_entries(copy)} == {copy_id}


def test_the_copy_leaves_claude_codes_store_and_the_workspace_as_they_were(session: Session) -> None:
    session.opening_turn()
    before = session.script.path.read_bytes()
    session.fork()
    assert session.script.path.read_bytes() == before
    claude_code_files = [path for path in (session.home / CLAUDE_CODE_DIRECTORY).rglob("*") if path.is_file()]
    assert claude_code_files == [session.script.path]
    assert list(session.workspace.iterdir()) == []


@pytest.mark.parametrize(("turn", "lacked"), [(None, []), (3, []), (None, ["a row the file lacks"])])
def test_a_compactions_kept_rows_are_named_by_the_copys_own_ids(
    session: Session, turn: int | None, lacked: list[str]
) -> None:
    session.opening_turn()
    kept = session.turn(2, TURN_2)
    summary = session.script.compaction("what was said", kept=[*kept, *lacked])
    session.turn(3, TURN_3)

    entries = read_entries(session.copy_of(session.fork(turn)))

    copied = {entry["forkedFrom"]["messageUuid"]: entry["uuid"] for entry in entries if "forkedFrom" in entry}
    (boundary,) = (entry for entry in entries if entry.get("subtype") == "compact_boundary")
    in_copy = [copied[kept[0]], copied[kept[1]], *lacked]
    assert boundary["compactMetadata"] == {
        "trigger": "manual",
        "preservedSegment": {"headUuid": in_copy[0], "anchorUuid": copied[summary], "tailUuid": in_copy[-1]},
        "preservedMessages": {"anchorUuid": copied[summary], "uuids": in_copy, "allUuids": in_copy},
    }


class WatchedStore(InMemorySessionStore):
    """The SDK's own store, which keeps what the SDK's fork appended to it."""

    appended: list[tuple[SessionKey, list[SessionStoreEntry]]]

    async def append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None:
        WatchedStore.appended.append((key, list(entries)))
        await super().append(key, entries)


@pytest.fixture
def watched_store(monkeypatch: pytest.MonkeyPatch) -> type[WatchedStore]:
    WatchedStore.appended = []
    monkeypatch.setattr(fork_module, "InMemorySessionStore", WatchedStore)
    return WatchedStore


@pytest.mark.parametrize("turn", [None, 2])
def test_a_copy_with_no_boundary_is_written_as_the_sdk_made_it(
    session: Session, watched_store: type[WatchedStore], turn: int | None
) -> None:
    session.opening_turn()
    session.turn(2, TURN_2)
    session.script.queued_command("é \N{LINE SEPARATOR}", source_uuid="a-message")
    copy = session.copy_of(session.fork(turn))

    (source_key, rows), (copy_key, made) = watched_store.appended
    assert source_key == {"project_key": copy.parent.name, "session_id": session.script.conversation_id}
    assert rows == read_entries(session.script.path)
    assert copy_key == {"project_key": copy.parent.name, "session_id": copy.stem}
    assert copy.read_bytes() == b"".join(json.dumps(entry, separators=(",", ":")).encode() + b"\n" for entry in made)
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600


LINE_ENDS = "a\x85b\N{LINE SEPARATOR}c\N{PARAGRAPH SEPARATOR}d"


@pytest.mark.parametrize("turn", [None, 3])
def test_every_row_with_a_line_end_json_leaves_raw_is_copied_whole_under_its_parent(
    session: Session, turn: int | None
) -> None:
    session.turns.record_sent_turn(1, TURN_2)
    session.script.user(f"the person's {LINE_ENDS}", uuid=TURN_2)
    session.script.assistant(f"the reply's {LINE_ENDS}")
    session.script.entry("user", message={"role": "user", "content": [{"type": "tool_result", "content": LINE_ENDS}]})
    session.turns.record_sent_turn(2, "a-folded-message")
    session.script.queued_command(f"the folded {LINE_ENDS}", source_uuid="a-folded-message")
    session.script.compaction(f"the summary's {LINE_ENDS}")
    session.script.assistant("reply")
    source = read_entries(session.script.path)
    session.turn(3, TURN_3)

    entries = read_entries(session.copy_of(session.fork(turn)))[:-1]

    assert len(entries) == len(source) + (2 if turn is None else 0)
    pairs = list(zip(entries, source, strict=False))
    assert [as_kept(entry) for entry, _ in pairs] == [as_kept(row) for _, row in pairs]
    copied = {row["uuid"]: entry["uuid"] for entry, row in pairs}
    assert [entry["forkedFrom"]["messageUuid"] for entry, _ in pairs] == list(copied)
    assert [entry["parentUuid"] for entry, _ in pairs] == [copied.get(row["parentUuid"]) for _, row in pairs]


def as_kept(entry: dict[str, Any]) -> dict[str, Any]:
    """An entry without the members the SDK's fork gives each copied row anew."""
    renewed = {"uuid", "parentUuid", "logicalParentUuid", "sessionId", "timestamp", "forkedFrom"}
    return {key: value for key, value in entry.items() if key not in renewed}


@pytest.mark.parametrize("turn", [None, 2])
def test_a_fork_removes_what_an_earlier_one_left(session: Session, turn: int | None) -> None:
    session.opening_turn()
    earlier = session.copy_of(session.fork())
    if turn is None:
        line = session.fork()
        assert list(earlier.parent.iterdir()) == [session.copy_of(line)]
    else:
        with pytest.raises(NoTurnPointError):
            session.fork(turn)
        assert not session.store.exists()
    assert not earlier.exists()


def test_a_conversation_id_the_sdk_refuses_fails_the_fork(session: Session) -> None:
    script = ScriptedTranscript(session.workspace, "not-a-uuid")
    script.user("one")
    with pytest.raises(ValueError, match=r"^Invalid session_id: not-a-uuid$"):
        session.fork_of("not-a-uuid")
    assert not session.store.exists()


def test_a_point_the_sdk_does_not_copy_fails_the_fork(session: Session) -> None:
    side = session.script.entry("assistant", isSidechain=True)
    session.turn(1, TURN_2)
    with pytest.raises(ValueError, match=rf"^Message {side} not found in session "):
        session.fork(1)
    assert not session.store.exists()


def test_a_ledger_that_does_not_read_fails_the_fork(session: Session) -> None:
    session.opening_turn()
    (session.engine_home / "turns").write_text("no line\n")
    with pytest.raises(ValueError, match=r"^not a line of the turns ledger: 'no line'$"):
        session.fork()


def test_a_transcript_that_cannot_be_read_fails_the_fork(session: Session) -> None:
    session.script.path.mkdir(parents=True)
    with pytest.raises(IsADirectoryError):
        session.fork()


# --- The redaction --------------------------------------------------------------------------


def test_the_placed_values_are_redacted_in_the_copy_alone(session: Session) -> None:
    quoted = 'a "quoted"\nkey é'
    record_placed_values(session.engine_home, {"A_TOKEN": SECRET, "A_KEY": quoted})
    session.script.user(f"it is {SECRET}, then {quoted}.")
    before = session.script.path.read_bytes()
    line = session.fork()
    copy = session.copy_of(line)
    entry, title = read_entries(copy)
    assert entry["message"]["content"] == "it is [REDACTED], then [REDACTED]."
    assert title["customTitle"] == "it is [REDACTED], then [REDACTED]. (fork)"
    assert int(line.split(" ")[1]) == copy.stat().st_size
    assert session.script.path.read_bytes() == before


def test_a_value_the_copys_title_would_cut_short_is_redacted_there(session: Session) -> None:
    record_placed_values(session.engine_home, {"A_TOKEN": SECRET})
    session.script.user(f"{'x' * 190} {SECRET}")
    copy = session.copy_of(session.fork()).read_text()
    assert SECRET[:6] not in copy


def test_a_value_with_a_line_separator_is_redacted(session: Session) -> None:
    value = "first é\N{LINE SEPARATOR}second"
    record_placed_values(session.engine_home, {"A_KEY": value})
    session.script.user(f"it is {value}.")
    entry, _ = read_entries(session.copy_of(session.fork()))
    assert entry["message"]["content"] == "it is [REDACTED]."


def test_no_record_of_placed_values_redacts_nothing(session: Session) -> None:
    session.script.user(f"it is {SECRET}")
    entry, _ = read_entries(session.copy_of(session.fork()))
    assert entry["message"]["content"] == f"it is {SECRET}"


def test_placed_values_that_do_not_read_fail_the_fork(session: Session) -> None:
    session.opening_turn()
    record = session.engine_home / "placed-values"
    record.write_text("1\n")
    with pytest.raises(RedactionFailed) as failure:
        session.fork()
    assert str(failure.value) == f"ValueError: a line is no JSON string at {record}"
    assert not session.store.exists()
