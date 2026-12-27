"""The record of the newest rewind: its two lines, and what is no record."""

from __future__ import annotations

from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.rewind_record import RecordedRewind, RewindRecord
from tai42_agents.claude_code.engine.turns_ledger import TurnsLedger


def _held(home: Path) -> str:
    return (home / "last-rewind").read_text()


@pytest.mark.parametrize(("restored", "line"), [(True, "3 true 5\n"), (False, "3 false 5\n")])
def test_a_rewind_is_recorded_begun_and_then_with_its_files_over(tmp_path: Path, restored: bool, line: str) -> None:
    turns = TurnsLedger(tmp_path)
    for turn in (3, 5):
        turns.record_sent_turn(turn, f"message-{turn}")
    turns.record_unopened("the-engines-own")
    record = RewindRecord(tmp_path)

    begun = record.begin(3, files_restored=restored)
    assert _held(tmp_path) == line
    assert record.read() == begun == RecordedRewind(3, restored, newest_turn=5, files_done=False)

    ended = record.end_files(begun)
    assert _held(tmp_path) == f"{line}files\n"
    assert record.read() == ended == RecordedRewind(3, restored, newest_turn=5, files_done=True)


def test_a_new_rewind_takes_the_place_of_the_one_that_stood(tmp_path: Path) -> None:
    record = RewindRecord(tmp_path)
    record.end_files(record.begin(3, files_restored=True))
    record.begin(2, files_restored=False)
    assert _held(tmp_path) == "2 false 2\n"


def test_no_record_reads_as_none_and_is_removed_as_none(tmp_path: Path) -> None:
    record = RewindRecord(tmp_path)
    record.remove()
    assert record.read() is None

    record.begin(3, files_restored=True)
    record.remove()
    assert record.read() is None


@pytest.mark.parametrize(
    "text",
    [
        "",
        "3",
        "3 true\n",
        "3 yes 3\n",
        "x true 3\n",
        "3 true x\n",
        "3 true 3\nother\n",
        "3 true 3\nfiles\nfiles\n",
    ],
)
def test_what_is_no_record_raises(tmp_path: Path, text: str) -> None:
    (tmp_path / "last-rewind").write_text(text)
    with pytest.raises(ValueError, match=r"^not a record of a rewind: ") as raised:
        RewindRecord(tmp_path).read()
    assert str(raised.value) == f"not a record of a rewind: {text!r}"
