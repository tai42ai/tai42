"""The allow-list of a whole-repository check: its file form, and which violations and entries it leaves to report."""

from __future__ import annotations

from pathlib import Path

import pytest

from _whole_repo_checks import allow_list
from _whole_repo_checks.allow_list import Entry, Violation


def _allow(root: Path, text: str) -> None:
    path = root / allow_list.allow_list_file("sample")
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")


def _violation(key: str, line: int = 1) -> Violation:
    return Violation(key, f"src/{key}.py:{line}", f"{key} is here")


def test_entries_are_read_and_printed_in_one_form(tmp_path: Path) -> None:
    text = "allowed a <> b (x3) -- the same -- text\nallowed name x2 -- a name of its own\n"
    _allow(tmp_path, text)
    entries = allow_list.read_allow_list(tmp_path, "sample")
    assert entries == [Entry("a <> b", 3, "the same -- text"), Entry("name x2", 1, "a name of its own")]
    assert "".join(f"{entry}\n" for entry in entries) == text


@pytest.mark.parametrize("line", ["allowed a", "allowed a -- ", "accepted a -- why", "", "allowed  -- why"])
def test_a_line_that_is_no_entry_is_refused_with_its_place(tmp_path: Path, line: str) -> None:
    _allow(tmp_path, f"allowed b -- why\n{line}\n")
    with pytest.raises(allow_list.AllowListError, match=r"sample\.txt:2: not"):
        allow_list.read_allow_list(tmp_path, "sample")


def test_a_key_allowed_twice_is_refused(tmp_path: Path) -> None:
    _allow(tmp_path, "allowed a -- one\nallowed a (x2) -- two\n")
    with pytest.raises(allow_list.AllowListError, match=r"sample\.txt:2: the key 'a' is allowed twice"):
        allow_list.read_allow_list(tmp_path, "sample")


def test_a_check_with_no_file_allows_nothing(tmp_path: Path) -> None:
    assert allow_list.read_allow_list(tmp_path, "sample") == []


def test_an_allowed_violation_leaves_nothing_to_report() -> None:
    entries = [Entry("a", 2, "why"), Entry("b", 1, "why")]
    violations = [_violation("a", 1), _violation("b"), _violation("a", 9)]
    assert allow_list.not_allowed(violations, entries) == []
    assert allow_list.gone_lines("sample", violations, entries) == []


def test_a_violation_that_is_not_allowed_is_printed_with_its_place_and_its_key() -> None:
    [violation] = allow_list.not_allowed([_violation("a", 7), _violation("b")], [Entry("b", 1, "w")])
    assert str(violation) == "src/a.py:7: a is here [a]"


def test_a_key_found_more_often_than_allowed_leaves_its_every_place() -> None:
    violations = [_violation("b"), _violation("a", 9), _violation("a", 7)]
    assert allow_list.not_allowed(violations, [Entry("a", 1, "w")]) == [
        _violation("a", 7),
        _violation("a", 9),
        _violation("b"),
    ]


def test_an_entry_whose_match_is_gone_is_reported() -> None:
    entries = [Entry("a", 3, "w"), Entry("b", 1, "w")]
    assert allow_list.not_allowed([_violation("a")], entries) == []
    assert allow_list.gone_lines("sample", [_violation("a")], entries) == [
        "gone: allowed a (x3) -- w (found x1: correct its count in scripts/_whole_repo_checks/allowed/sample.txt)",
        "gone: allowed b -- w (remove it from scripts/_whole_repo_checks/allowed/sample.txt)",
    ]
