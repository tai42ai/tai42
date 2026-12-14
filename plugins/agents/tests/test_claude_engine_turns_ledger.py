"""The turns ledger: its lines under every change, what a read answers, and what a failed write leaves."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.turns_ledger import Cut, TurnsLedger


@pytest.fixture
def ledger(tmp_path: Path) -> TurnsLedger:
    return TurnsLedger(tmp_path)


def _hold(home: Path, *lines: str) -> None:
    (home / "turns").write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")


def _held(home: Path) -> list[str]:
    text = (home / "turns").read_text(encoding="utf-8")
    assert not text or text.endswith("\n")
    return text.splitlines()


# --- What a read answers --------------------------------------------------------------------


def test_a_home_with_no_file_holds_no_turn(ledger: TurnsLedger, tmp_path: Path) -> None:
    recorded = ledger.read()

    assert recorded.first_message(1) is None
    assert recorded.unopened == ()
    assert recorded.cut is None
    assert list(tmp_path.iterdir()) == []


def test_a_read_answers_each_kind_of_line(ledger: TurnsLedger, tmp_path: Path) -> None:
    _hold(tmp_path, "1 a", "3 c", "cut d", "5 e", "unopened f", "unopened g")

    recorded = ledger.read()

    assert recorded.first_message(1) == "a"
    assert recorded.first_message(2) is None
    assert recorded.first_message(5) == "e"
    assert recorded.unopened == ("f", "g")
    assert recorded.cut == Cut("d")


def test_a_cut_to_the_empty_conversation_names_no_message(ledger: TurnsLedger, tmp_path: Path) -> None:
    _hold(tmp_path, "cut empty")

    assert ledger.read().cut == Cut(None)


def test_a_read_is_what_the_file_held_then(ledger: TurnsLedger) -> None:
    ledger.record_sent_turn(1, "a")
    recorded = ledger.read()
    ledger.empty()

    assert recorded.first_message(1) == "a"
    assert ledger.read().first_message(1) is None


@pytest.mark.parametrize("line", ["", "1", "1 ", "cut ", "unopened ", "one a", "-1 a", "² a", "1 a b", "1  a"])
def test_what_is_no_line_of_the_ledger_is_refused(ledger: TurnsLedger, tmp_path: Path, line: str) -> None:
    _hold(tmp_path, "1 a", line)

    with pytest.raises(ValueError, match=f"^{re.escape(f'not a line of the turns ledger: {line!r}')}$"):
        ledger.read()


def test_a_change_to_a_file_it_cannot_read_raises_and_leaves_it(ledger: TurnsLedger, tmp_path: Path) -> None:
    _hold(tmp_path, "1 a", "2")

    with pytest.raises(ValueError, match=r"^not a line of the turns ledger: '2'$"):
        ledger.empty()
    assert _held(tmp_path) == ["1 a", "2"]


# --- The turns ------------------------------------------------------------------------------


def test_a_sent_turn_is_appended_and_drops_the_unopened_lines(ledger: TurnsLedger, tmp_path: Path) -> None:
    ledger.record_sent_turn(1, "a")
    ledger.record_unopened("b")
    ledger.record_unopened("c")
    assert _held(tmp_path) == ["1 a", "unopened b", "unopened c"]

    ledger.record_sent_turn(2, "d")

    assert _held(tmp_path) == ["1 a", "2 d"]


def test_a_sent_turn_follows_a_standing_cut(ledger: TurnsLedger, tmp_path: Path) -> None:
    _hold(tmp_path, "1 a", "cut b")

    ledger.record_sent_turn(3, "c")

    assert _held(tmp_path) == ["1 a", "cut b", "3 c"]


def test_an_opened_turn_drops_the_unopened_lines_before_it_alone(ledger: TurnsLedger, tmp_path: Path) -> None:
    _hold(tmp_path, "1 a", "cut x", "unopened b", "unopened c", "unopened d")

    ledger.open_unopened(2, "c")

    assert _held(tmp_path) == ["1 a", "cut x", "2 c", "unopened d"]


def test_a_turn_opened_after_a_reset_gets_no_line(ledger: TurnsLedger, tmp_path: Path) -> None:
    ledger.record_unopened("b")
    ledger.empty()
    ledger.record_unopened("c")

    ledger.open_unopened(2, "b")

    assert _held(tmp_path) == ["unopened c"]


def test_a_take_numbers_the_first_held_turn_and_drops_every_other(ledger: TurnsLedger, tmp_path: Path) -> None:
    _hold(tmp_path, "1 a", "unopened b", "unopened c", "unopened d")

    ledger.take_unopened(2, "c")

    assert _held(tmp_path) == ["1 a", "2 c"]


def test_a_turn_with_its_line_from_the_take_keeps_it_at_the_send(ledger: TurnsLedger, tmp_path: Path) -> None:
    ledger.record_unopened("b")
    ledger.take_unopened(1, "b")

    ledger.record_sent_turn(1, "minted")

    assert _held(tmp_path) == ["1 b"]


def test_a_take_after_a_reset_leaves_the_line_to_the_send(ledger: TurnsLedger, tmp_path: Path) -> None:
    ledger.record_unopened("b")
    ledger.empty()
    ledger.record_unopened("c")

    ledger.take_unopened(2, "b")
    assert _held(tmp_path) == []

    ledger.record_sent_turn(2, "minted")
    assert _held(tmp_path) == ["2 minted"]


def test_a_turn_with_no_line_drops_the_unopened_lines_that_stood(ledger: TurnsLedger, tmp_path: Path) -> None:
    _hold(tmp_path, "1 a", "unopened b", "unopened c")
    stood = ledger.read().unopened
    ledger.record_unopened("d")

    ledger.drop_unopened(stood)

    assert _held(tmp_path) == ["1 a", "unopened d"]


# --- The cut --------------------------------------------------------------------------------


def test_a_cut_keeps_the_turns_before_it_alone(ledger: TurnsLedger, tmp_path: Path) -> None:
    _hold(tmp_path, "1 a", "2 b", "3 c", "unopened d")

    ledger.cut_before(2, to_empty=False)

    assert _held(tmp_path) == ["1 a", "cut b"]


def test_a_cut_replaces_the_one_that_stood(ledger: TurnsLedger, tmp_path: Path) -> None:
    _hold(tmp_path, "1 a", "2 b", "cut c", "4 d")

    ledger.cut_before(2, to_empty=False)

    assert _held(tmp_path) == ["1 a", "cut b"]


def test_a_cut_at_the_empty_point_keeps_the_earlier_turns(ledger: TurnsLedger, tmp_path: Path) -> None:
    _hold(tmp_path, "1 a", "2 b")

    ledger.cut_before(2, to_empty=True)

    assert _held(tmp_path) == ["1 a", "cut empty"]


def test_a_cut_before_a_turn_with_no_line_is_refused(ledger: TurnsLedger, tmp_path: Path) -> None:
    _hold(tmp_path, "1 a")

    with pytest.raises(ValueError, match=r"^turn 2 has no line in the turns ledger$"):
        ledger.cut_before(2, to_empty=False)
    assert _held(tmp_path) == ["1 a"]


@pytest.mark.parametrize("cut", ["cut b", "cut empty"])
def test_dropping_the_cut_leaves_every_other_line(ledger: TurnsLedger, tmp_path: Path, cut: str) -> None:
    _hold(tmp_path, "1 a", cut, "3 c", "unopened d")

    ledger.drop_cut()

    assert _held(tmp_path) == ["1 a", "3 c", "unopened d"]


def test_emptying_drops_every_line(ledger: TurnsLedger, tmp_path: Path) -> None:
    _hold(tmp_path, "1 a", "cut b", "3 c", "unopened d")

    ledger.empty()

    assert _held(tmp_path) == []


# --- The write ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        lambda ledger: ledger.record_sent_turn(1, "other"),
        lambda ledger: ledger.open_unopened(2, "gone"),
        lambda ledger: ledger.take_unopened(2, "gone"),
        lambda ledger: ledger.drop_unopened(["gone"]),
        lambda ledger: ledger.drop_cut(),
    ],
)
def test_a_change_that_leaves_every_line_writes_nothing(
    ledger: TurnsLedger, tmp_path: Path, change: Callable[[TurnsLedger], None]
) -> None:
    _hold(tmp_path, "1 a")
    before = (tmp_path / "turns").stat()

    change(ledger)

    after = (tmp_path / "turns").stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_emptying_a_home_with_no_file_makes_none(ledger: TurnsLedger, tmp_path: Path) -> None:
    ledger.empty()

    assert list(tmp_path.iterdir()) == []


def test_a_write_that_fails_raises_and_loses_no_line(
    ledger: TurnsLedger, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold(tmp_path, "1 a", "unopened b")

    def full_disk(descriptor: int) -> None:
        raise OSError("no space left")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", full_disk)
        with pytest.raises(OSError, match=r"^no space left$"):
            ledger.record_sent_turn(2, "c")
    assert _held(tmp_path) == ["1 a", "unopened b"]

    ledger.record_sent_turn(2, "c")
    assert _held(tmp_path) == ["1 a", "2 c"]


def test_a_torn_write_of_an_earlier_process_is_neither_read_nor_kept(ledger: TurnsLedger, tmp_path: Path) -> None:
    _hold(tmp_path, "1 a")
    (tmp_path / "turns.new").write_text("1 a\n2 torn-in-the-mid", encoding="utf-8")
    assert ledger.read().first_message(2) is None

    ledger.record_sent_turn(2, "b")

    assert _held(tmp_path) == ["1 a", "2 b"]
    assert [path.name for path in tmp_path.iterdir()] == ["turns"]


def test_the_lines_reach_the_disk_before_they_take_the_name(
    ledger: TurnsLedger, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold(tmp_path, "1 a")
    synced: list[tuple[int, list[str]]] = []

    def record(descriptor: int) -> None:
        synced.append((os.fstat(descriptor).st_ino, _held(tmp_path)))

    monkeypatch.setattr(os, "fsync", record)
    ledger.record_sent_turn(2, "b")

    assert synced == [
        ((tmp_path / "turns").stat().st_ino, ["1 a"]),
        (tmp_path.stat().st_ino, ["1 a", "2 b"]),
    ]
