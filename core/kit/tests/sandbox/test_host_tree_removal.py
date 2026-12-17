"""The removal of a host directory tree a sandbox's processes wrote, whatever modes they left on its directories."""

from __future__ import annotations

import inspect
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tai42_kit.capability_testing import argv_without_capabilities
from tai42_kit.sandbox.closed_directory_testing import make_unwritable_directory
from tai42_kit.sandbox.host_tree_removal import remove_host_tree
from tai42_kit.time_testing import WAIT_TIMEOUT_S

# Removes the tree its argument names on a host that refuses every mode change.
_REMOVAL_WITH_CHMOD_REFUSED = """\
import errno, os, sys
from tai42_kit.sandbox.host_tree_removal import remove_host_tree

def refuse(*args, **kwargs):
    raise PermissionError(errno.EPERM, "Operation not permitted")

os.chmod = refuse
remove_host_tree(sys.argv[1])
"""

from ..descriptor_limit import at_descriptor_limit  # noqa: TID252 shared across the suite's packages


def _closed_to_its_owner(tree: Path) -> None:
    """Leave under ``tree`` what a session's processes may: a directory its owner cannot write, and one it cannot
    read or search, each holding a file."""
    make_unwritable_directory(tree / "go" / "pkg" / "mod" / "m@v1")
    closed = tree / "closed"
    (closed / "inner").mkdir(parents=True)
    (closed / "inner" / "f").write_text("x")
    (closed / "inner").chmod(0o000)
    closed.chmod(0o000)
    tree.chmod(0o555)


def _frame_depth() -> int:
    """The number of frames on the stack of the caller."""
    depth, frame = 0, inspect.currentframe()
    while frame is not None:
        depth, frame = depth + 1, frame.f_back
    return depth - 1


def test_a_tree_holding_directories_closed_to_their_owner_is_removed(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    _closed_to_its_owner(tree)

    remove_host_tree(tree)

    assert list(tmp_path.iterdir()) == []


def test_a_tree_named_from_a_directory_descriptor_is_removed(tmp_path: Path) -> None:
    (tmp_path / "tree").mkdir()
    _closed_to_its_owner(tmp_path / "tree")
    parent = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        remove_host_tree("tree", dir_fd=parent)
    finally:
        os.close(parent)

    assert list(tmp_path.iterdir()) == []


def test_a_tree_closed_to_its_owner_deeper_than_the_recursion_limit_is_removed(tmp_path: Path) -> None:
    # The limit is set here, a little above this frame's depth, so the tree's depth asks no more open
    # directories of the removal than any host allows.
    limit = _frame_depth() + 64
    deepest = tmp_path / "tree"
    deepest.mkdir()
    for _ in range(limit + 1):
        deepest /= "d"
        deepest.mkdir()
    make_unwritable_directory(deepest / "closed")

    kept = sys.getrecursionlimit()
    sys.setrecursionlimit(limit)
    try:
        remove_host_tree(tmp_path / "tree")
    finally:
        sys.setrecursionlimit(kept)

    assert list(tmp_path.iterdir()) == []


def test_a_tree_closed_to_its_owner_deeper_than_the_free_file_descriptors_is_removed(tmp_path: Path) -> None:
    deepest = tmp_path / "tree"
    deepest.mkdir()
    for _ in range(64):
        deepest /= "d"
        deepest.mkdir()
    make_unwritable_directory(deepest / "closed")
    with at_descriptor_limit(free=8):
        remove_host_tree(tmp_path / "tree")

    assert list(tmp_path.iterdir()) == []


def test_a_link_in_the_tree_is_removed_and_what_it_names_left_as_it_was(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    (outside / "kept").mkdir(parents=True)
    (outside / "kept" / "f").write_text("x")
    (outside / "kept").chmod(0o500)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "link").symlink_to(outside / "kept", target_is_directory=True)
    _closed_to_its_owner(tree)

    remove_host_tree(tree)

    assert [path.name for path in tmp_path.iterdir()] == ["outside"]
    assert stat.S_IMODE((outside / "kept").stat().st_mode) == 0o500
    assert (outside / "kept" / "f").read_text() == "x"


def test_a_directory_moved_out_of_the_tree_during_the_removal_stops_it_before_it_climbs_out_of_the_moved_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tree" / "a" / "b").mkdir(parents=True)
    (tmp_path / "tree" / "a" / "b" / "f").write_text("x")
    (tmp_path / "tree" / "c").mkdir()
    (tmp_path / "c").mkdir()
    unlink = os.unlink

    def unlink_then_move_a_out(name: str, *, dir_fd: int | None = None) -> None:
        unlink(name, dir_fd=dir_fd)
        (tmp_path / "tree" / "a").rename(tmp_path / "moved")

    monkeypatch.setattr(os, "unlink", unlink_then_move_a_out)
    with pytest.raises(OSError, match="moved during its removal"):
        remove_host_tree(tmp_path / "tree")
    monkeypatch.undo()

    assert sorted(path.name for path in tmp_path.iterdir()) == ["c", "moved", "tree"]
    assert list((tmp_path / "moved").iterdir()) == []


def test_a_subdirectory_gone_after_the_walk_emptied_it_is_passed_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tree" / "sub").mkdir(parents=True)
    (tmp_path / "tree" / "sub" / "f").write_text("x")
    (tmp_path / "tree" / "g").write_text("y")
    open_ = os.open
    removed: list[Path] = []

    def remove_sub_then_open(path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if path == ".." and not removed:
            removed.append(tmp_path / "tree" / "sub")
            os.rmdir(removed[0])
        return open_(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", remove_sub_then_open)
    remove_host_tree(tmp_path / "tree")
    monkeypatch.undo()

    assert removed
    assert list(tmp_path.iterdir()) == []


def test_a_tree_that_is_gone_raises_file_not_found(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        remove_host_tree(tmp_path / "gone")


def test_a_directory_whose_mode_the_host_will_not_change_fails_the_removal(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    make_unwritable_directory(tree / "held")

    removal = subprocess.run(
        argv_without_capabilities([sys.executable, "-c", _REMOVAL_WITH_CHMOD_REFUSED, str(tree)]),
        capture_output=True,
        text=True,
        timeout=WAIT_TIMEOUT_S,
        check=False,
    )

    assert removal.returncode == 1, removal.stderr
    assert removal.stderr.splitlines()[-1] == "PermissionError: [Errno 1] Operation not permitted"
    assert (tree / "held" / "f").read_text() == "x"
