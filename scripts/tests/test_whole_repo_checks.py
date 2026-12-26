"""The runner of the whole-repository checks, over checks made up for each case."""

from __future__ import annotations

from pathlib import Path

import pytest

import whole_repo_checks
from _whole_repo_checks.allow_list import Violation, allow_list_file, how_to_allow
from _whole_repo_checks.check import Check


def _check(name: str, *keys: str) -> Check:
    found = [Violation(key, f"{key}.py:1", f"{key} is here") for key in keys]
    return Check(name, lambda _root: found, "Use the one that is there.")


def _broken(_root: Path) -> list[Violation]:
    raise RuntimeError("the tool is missing")


def _allow(root: Path, name: str, text: str) -> None:
    path = root / allow_list_file(name)
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")


def test_a_tree_without_a_violation_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert whole_repo_checks.main([], root=tmp_path, checks=[_check("one")]) == 0
    assert capsys.readouterr().out == "one: passed, 0 found, 0 gone, 0 allowed\n"


def test_an_allowed_violation_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _allow(tmp_path, "one", "allowed a -- w\nallowed b (x2) -- w\n")
    assert whole_repo_checks.main([], root=tmp_path, checks=[_check("one", "a", "b", "b")]) == 0
    assert capsys.readouterr().out == "one: passed, 0 found, 0 gone, 2 allowed\n"


def test_every_violation_is_printed_and_fails_with_what_to_do(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert whole_repo_checks.main([], root=tmp_path, checks=[_check("one", "b", "a")]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "a.py:1: a is here [a]",
        "b.py:1: b is here [b]",
        "one: Use the one that is there.",
        how_to_allow("one"),
        "one: FAILED, 2 found, 0 gone, 0 allowed",
    ]


def test_an_allowed_violation_that_is_gone_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _allow(tmp_path, "one", "allowed a -- w\n")
    assert whole_repo_checks.main([], root=tmp_path, checks=[_check("one")]) == 1
    assert capsys.readouterr().out.splitlines() == [
        f"gone: allowed a -- w (remove it from {allow_list_file('one')})",
        "one: FAILED, 0 found, 1 gone, 1 allowed",
    ]


def test_a_check_that_cannot_run_fails_and_the_next_still_reports(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    checks = [Check("one", _broken, ""), _check("two")]
    assert whole_repo_checks.main([], root=tmp_path, checks=checks) == 1
    printed = capsys.readouterr()
    assert "RuntimeError: the tool is missing" in printed.err
    assert "one: FAILED, it could not run" in printed.out
    assert "two: passed" in printed.out


def test_only_the_named_checks_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert whole_repo_checks.main(["two"], root=tmp_path, checks=[Check("one", _broken, ""), _check("two")]) == 0
    assert capsys.readouterr().out == "two: passed, 0 found, 0 gone, 0 allowed\n"


def test_an_unknown_name_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as refused:
        whole_repo_checks.main(["three"], root=tmp_path, checks=[_check("one")])
    assert refused.value.code == 2
