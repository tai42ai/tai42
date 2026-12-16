"""The conversation's end in each state of the file, the chain from it, and the record that cuts it."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.conversation_end import (
    ConversationEnd,
    append_cut_record,
    read_conversation_chain,
    read_conversation_end,
    read_cut_rows,
)

from ._claude_conversation_home import ConversationHome
from ._claude_transcript_fake import ScriptedTranscript


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ConversationHome:
    home = ConversationHome(tmp_path, monkeypatch)
    home.store_scripted_id()
    return home


@pytest.fixture(params=[False, True], ids=["alone", "connected"])
def connected(request: pytest.FixtureRequest) -> bool:
    return request.param


def end_of(home: ConversationHome, connected: bool) -> ConversationEnd:
    """The end as the file holds it, read with Claude Code connected or not."""

    async def read() -> ConversationEnd:
        if not connected:
            return read_conversation_end(home.conversation.transcript())
        client = (await home.conversation.connect(home.client)).client
        try:
            return read_conversation_end(home.conversation.transcript())
        finally:
            await client.disconnect()

    return asyncio.run(read())


def chain_of(home: ConversationHome) -> frozenset[str]:
    transcript = home.conversation.transcript()
    return read_conversation_chain(transcript, read_conversation_end(transcript))


def last_row(entry: str) -> ConversationEnd:
    return ConversationEnd(entry, is_recorded=False)


def recorded(entry: str | None) -> ConversationEnd:
    return ConversationEnd(entry, is_recorded=True)


# --- The end --------------------------------------------------------------------------------


def test_with_no_record_the_end_is_the_last_stored_row(home: ConversationHome, connected: bool) -> None:
    home.script.user("one")
    last = home.script.assistant("reply")
    home.script.unlinked({"type": "cost-state", "totalCostUSD": 1.5})
    assert end_of(home, connected) == last_row(last)


def test_an_empty_file_ends_nowhere(home: ConversationHome, connected: bool) -> None:
    home.script.unlinked({"type": "cost-state", "totalCostUSD": 1.5})
    assert end_of(home, connected) == ConversationEnd(None, is_recorded=False)


def test_rows_stored_after_a_record_end_the_conversation_at_the_last_of_them(
    home: ConversationHome, connected: bool
) -> None:
    point = home.script.assistant("one")
    home.script.user("two")
    home.script.record(point, explicit=True)
    home.script.last = point
    home.script.user("instead")
    last = home.script.assistant("reply")
    assert end_of(home, connected) == last_row(last)


@pytest.mark.parametrize("ended", ["in order", "killed", "with its prompt alone", "after a compaction"])
def test_a_turn_under_a_cut_ends_the_conversation_at_its_last_row(
    home: ConversationHome, connected: bool, ended: str
) -> None:
    point = home.script.assistant("one")
    home.script.user("dropped")
    home.script.record(point, explicit=True, rewound=True, cutUuid="dropped")
    home.script.last = point
    last = home.script.user("under the cut")
    if ended != "with its prompt alone":
        last = home.script.assistant("reply")
    if ended == "in order":
        home.script.record(last)
    if ended == "after a compaction":
        home.script.compaction("what was said")
        last = home.script.user("after it")
    assert end_of(home, connected) == last_row(last)


@pytest.mark.parametrize("named", ["the last row", "an earlier row", "a row the file lacks"])
def test_claude_codes_own_record_moves_the_end_nowhere(home: ConversationHome, connected: bool, named: str) -> None:
    earlier = home.script.user("one")
    # A folded prompt's attachment last.
    last = home.script.queued_command("two", source_uuid="the-message")
    leaf = {"the last row": last, "an earlier row": earlier, "a row the file lacks": "no-row-has-it"}[named]
    home.script.record(leaf)
    assert end_of(home, connected) == last_row(last)


@pytest.mark.parametrize("claude_codes_after", [False, True])
def test_the_acts_record_with_no_row_after_it_ends_the_conversation_at_its_leaf(
    home: ConversationHome, connected: bool, claude_codes_after: bool
) -> None:
    point = home.script.assistant("one")
    last = home.script.user("two")
    home.script.record(point, explicit=True, rewound=True, cutUuid=last)
    if claude_codes_after:
        home.script.record(last)
    assert end_of(home, connected) == recorded(point)


def test_the_acts_record_at_a_null_leaf_is_the_empty_conversation(home: ConversationHome, connected: bool) -> None:
    home.script.user("one")
    home.script.record(None, explicit=True, rewound=True, cutUuid="one")
    assert end_of(home, connected) == recorded(None)
    assert chain_of(home) == frozenset()


def test_a_boundary_after_the_record_ends_the_conversation_at_the_last_row(
    home: ConversationHome, connected: bool
) -> None:
    point = home.script.assistant("one")
    home.script.record(point, explicit=True)
    home.script.compaction("what was said")
    last = home.script.user("three")
    assert end_of(home, connected) == last_row(last)


@pytest.mark.parametrize("kind", ["file snapshot", "fork briefing", "sidechain", "progress"])
def test_a_row_claude_code_does_not_store_is_never_the_end(home: ConversationHome, connected: bool, kind: str) -> None:
    last = home.script.user("one")
    match kind:
        case "file snapshot":
            home.script.entry("system", subtype="file_snapshot")
        case "fork briefing":
            home.script.attachment("fork_briefing")
        case "sidechain":
            home.script.entry("assistant", isSidechain=True)
        case "progress":
            home.script.entry("progress")
    assert end_of(home, connected) == last_row(last)


def test_a_torn_last_line_is_skipped_and_the_end_is_what_stands_before_it(
    home: ConversationHome, connected: bool
) -> None:
    last = home.script.user("one")
    with home.script.path.open("a", encoding="utf-8") as file:
        file.write('{"type":"user","uuid":"torn","parentUu')
    assert end_of(home, connected) == last_row(last)


def test_an_empty_line_is_skipped(home: ConversationHome, connected: bool) -> None:
    last = home.script.user("one")
    home.script.line("")
    assert end_of(home, connected) == last_row(last)


def test_a_whole_last_row_without_its_newline_is_the_end(home: ConversationHome, connected: bool) -> None:
    home.script.user("one")
    row = {"type": "assistant", "uuid": "the-last-row", "parentUuid": home.script.last, "isSidechain": False}
    with home.script.path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(row))
    assert end_of(home, connected) == last_row("the-last-row")


# --- The chain ------------------------------------------------------------------------------


def test_the_chain_is_the_walk_back_from_the_end(home: ConversationHome) -> None:
    first = home.script.user("one")
    point = home.script.assistant("reply")
    home.script.user("two")
    home.script.assistant("reply")
    home.script.last = point
    instead = home.script.user("instead")
    assert chain_of(home) == {first, point, instead}


def test_the_chain_from_the_acts_record_leaves_the_rows_after_its_leaf(home: ConversationHome) -> None:
    first = home.script.user("one")
    point = home.script.assistant("reply")
    dropped = home.script.user("two")
    home.script.record(point, explicit=True, rewound=True, cutUuid=dropped)
    assert chain_of(home) == {first, point}


def test_a_parent_the_file_does_not_hold_ends_the_chain(home: ConversationHome) -> None:
    home.script.last = "a parent no line holds"
    message = home.script.user("one")
    assert chain_of(home) == {message}


def test_a_loop_of_parents_ends_the_chain(home: ConversationHome) -> None:
    first, second, newest = (f"{digit * 8}-0000-4000-8000-000000000000" for digit in "123")
    home.script.last = second
    home.script.user("one", uuid=first)
    home.script.user("two", uuid=second)
    home.script.user("three", uuid=newest)
    assert chain_of(home) == {first, second, newest}


def test_what_is_behind_a_compaction_is_off_the_chain(home: ConversationHome) -> None:
    before = [home.script.user("one"), home.script.assistant("reply")]
    summary = home.script.compaction("what was said")
    after = home.script.user("three")
    chain = chain_of(home)
    assert chain.isdisjoint(before)
    assert {summary, after} <= chain


def kept_rows(script: ScriptedTranscript) -> tuple[str, list[str], str, str]:
    """A compaction that kept two rows: the row before them, the kept rows, the summary, the row after."""
    script.user("one")
    dropped = script.assistant("reply")
    kept = [script.user("two"), script.assistant("reply to two")]
    summary = script.compaction("what was said", kept=kept)
    after = script.user("three")
    return dropped, kept, summary, after


def test_the_rows_a_compaction_kept_are_on_the_chain_from_an_end_after_its_boundary(home: ConversationHome) -> None:
    dropped, kept, summary, after = kept_rows(home.script)
    chain = chain_of(home)
    assert {summary, *kept, after} <= chain
    assert dropped not in chain


def test_the_rows_a_compaction_kept_are_on_the_chain_from_an_end_the_list_names(home: ConversationHome) -> None:
    dropped, kept, summary, _ = kept_rows(home.script)
    home.script.record(kept[0], explicit=True)
    assert chain_of(home) >= {kept[0], summary}
    assert kept[1] not in chain_of(home)
    assert dropped not in chain_of(home)


# --- What a cut dropped ---------------------------------------------------------------------


def test_a_cut_dropped_the_rows_from_the_entry_its_record_names_up_to_the_record(home: ConversationHome) -> None:
    point = home.script.user("one")
    dropped = [home.script.user("two"), home.script.assistant("reply"), home.script.user("three")]
    home.script.record(point, explicit=True, rewound=True, cutUuid=dropped[0])
    home.script.last = point
    under_it = home.script.user("instead")
    home.script.record(point, explicit=True, rewound=True, cutUuid=under_it)
    assert read_cut_rows(home.conversation.transcript()) == {*dropped, under_it}


@pytest.mark.parametrize("named", [{}, {"cutUuid": "no-row-has-it"}, {"cutUuid": "after-it"}])
def test_a_record_that_names_no_entry_before_it_dropped_nothing(home: ConversationHome, named: dict[str, str]) -> None:
    point = home.script.user("one")
    home.script.record(point, explicit=True, rewound=True, **named)
    home.script.user("two", uuid="after-it")
    assert read_cut_rows(home.conversation.transcript()) == frozenset()


# --- The record of a cut --------------------------------------------------------------------


def record_line(point: str | None, cut_entry: str) -> str:
    leaf = json.dumps(point)
    return (
        f'{{"type":"last-prompt","leafUuid":{leaf},"explicit":true,"rewound":true,"cutUuid":"{cut_entry}",'
        '"sessionId":"the-id"}'
    )


@pytest.mark.parametrize("point", ["the-point", None])
@pytest.mark.parametrize(
    "last_line",
    ['{"type":"user"}\n', '{"type":"user"}', '{"type":"user","uui'],
    ids=["whole", "whole without its newline", "torn"],
)
def test_the_cuts_record_is_appended_on_a_line_of_its_own(tmp_path: Path, point: str | None, last_line: str) -> None:
    transcript = tmp_path / "conversation.jsonl"
    transcript.write_text(last_line, encoding="utf-8")

    append_cut_record(transcript, conversation_id="the-id", point=point, cut_entry="the-entry")

    assert transcript.read_text(encoding="utf-8") == f"{last_line}\n{record_line(point, 'the-entry')}\n"


def test_the_cuts_record_is_one_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transcript = tmp_path / "conversation.jsonl"
    transcript.write_text('{"type":"user"}\n', encoding="utf-8")
    written: list[bytes] = []
    write = os.write

    def watch(fd: int, data: bytes) -> int:
        written.append(bytes(data))
        return write(fd, data)

    monkeypatch.setattr(os, "write", watch)
    append_cut_record(transcript, conversation_id="the-id", point="a", cut_entry="b")

    assert written == [f"\n{record_line('a', 'b')}\n".encode()]


def test_an_append_cut_short_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transcript = tmp_path / "conversation.jsonl"
    write = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: write(fd, data[:5]))
    length = len(record_line("a", "b")) + 2
    with pytest.raises(OSError, match=rf"^5 of the record's {length} bytes were appended to "):
        append_cut_record(transcript, conversation_id="the-id", point="a", cut_entry="b")


def test_a_second_cut_is_appended_after_the_first(tmp_path: Path) -> None:
    transcript = tmp_path / "conversation.jsonl"
    append_cut_record(transcript, conversation_id="the-id", point="a", cut_entry="b")
    append_cut_record(transcript, conversation_id="the-id", point=None, cut_entry="c")
    assert transcript.read_text(encoding="utf-8") == f"\n{record_line('a', 'b')}\n\n{record_line(None, 'c')}\n"


def test_an_append_that_fails_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        append_cut_record(tmp_path / "no" / "conversation.jsonl", conversation_id="the-id", point=None, cut_entry="b")
