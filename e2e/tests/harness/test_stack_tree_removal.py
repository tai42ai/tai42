"""A stack's teardown removes its directories whole and names each entry it could not remove."""

from __future__ import annotations

from pathlib import Path

import pytest

from tai42_e2e.stack import remove_tree

pytestmark = pytest.mark.needs("no-stack")


def test_a_directory_is_removed_whole(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    (tree / "inner").mkdir(parents=True)
    (tree / "inner" / "file").write_text("x", encoding="utf-8")

    assert remove_tree(tree) == []
    assert not tree.exists()


def test_a_directory_no_run_made_is_nothing_to_remove(tmp_path: Path) -> None:
    assert remove_tree(tmp_path / "never-made") == []


def test_an_entry_that_cannot_be_removed_is_named(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    locked = tree / "locked"
    locked.mkdir(parents=True)
    (locked / "file").write_text("x", encoding="utf-8")
    locked.chmod(0o500)
    try:
        failures = remove_tree(tree)
    finally:
        locked.chmod(0o700)
    assert [failure.split(":", 1)[0] for failure in failures] == [
        f"remove {locked / 'file'}",
        f"remove {locked}",
        f"remove {tree}",
    ]
    assert all("PermissionError" in failure or "OSError" in failure for failure in failures)
