"""Unit tests for ``AsyncLocalDriver`` against a real temp directory."""

from __future__ import annotations

import asyncio
import errno
import os
import re
import shutil
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

import tai42_storage_local.driver as driver_module
from tai42_storage_local.driver import AsyncLocalDriver


def _driver(tmp_path, create_dirs: bool = True) -> AsyncLocalDriver:
    return AsyncLocalDriver(root_path=str(tmp_path), create_dirs=create_dirs)


def _passes_counted(monkeypatch, driver: AsyncLocalDriver) -> list[Path]:
    """Record each pass a write makes over the tree: every pass reads the root first, once."""
    real_root_stands = driver._root_stands
    passes: list[Path] = []

    def _counted(root: Path) -> None:
        passes.append(root)
        real_root_stands(root)

    monkeypatch.setattr(driver, "_root_stands", _counted)
    return passes


async def _within_seconds(write: Awaitable[None]) -> None:
    """Await ``write``, failing where it has not ended after 5 s."""
    await asyncio.wait_for(write, 5)


def _tree_changes_at_first_call(
    monkeypatch, name: str, at: Path, passes: list[Path], change: Callable[[], None]
) -> list[Path]:
    """Patch ``os.<name>`` to run ``change`` before its first call on ``at`` inside a pass, then call through.

    ``change`` may raise in the call's place. Answers the paths it fired on.
    """
    real_call = getattr(os, name)
    fired: list[Path] = []

    def _changed_first(target: Any, *args: Any, **kwargs: Any) -> Any:
        if not fired and passes and Path(target) == at:
            fired.append(at)
            change()
        return real_call(target, *args, **kwargs)

    monkeypatch.setattr(driver_module.os, name, _changed_first)
    return fired


_MISSING_PARENT = "No directory for {}: a parent is missing and the store does not create directories"


# --- text I/O ---------------------------------------------------------------


async def test_write_then_read_file(tmp_path):
    driver = _driver(tmp_path)
    await driver.write_file("a.txt", "hello")
    assert await driver.read_file("a.txt") == "hello"


async def test_write_file_creates_parent_dirs(tmp_path):
    driver = _driver(tmp_path)
    await driver.write_file("nested/deep/a.txt", "x")
    assert (tmp_path / "nested" / "deep" / "a.txt").read_text() == "x"


async def test_write_file_no_create_dirs_missing_parent_is_refused(tmp_path, monkeypatch):
    driver = _driver(tmp_path, create_dirs=False)
    passes = _passes_counted(monkeypatch, driver)

    with pytest.raises(ValueError, match=f"^{re.escape(_MISSING_PARENT.format('nested/a.txt'))}$"):
        await _within_seconds(driver.write_file("nested/a.txt", "x"))

    assert len(passes) == 1
    assert list(tmp_path.iterdir()) == []


async def test_read_file_missing_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        await _driver(tmp_path).read_file("nope.txt")


# --- binary I/O -------------------------------------------------------------


async def test_write_then_read_bytes_identical(tmp_path):
    driver = _driver(tmp_path)
    payload = bytes(range(256)) * 4  # not valid UTF-8
    await driver.write_bytes("blob.bin", payload)
    assert await driver.read_bytes("blob.bin") == payload


async def test_write_bytes_creates_parent_dirs(tmp_path):
    driver = _driver(tmp_path)
    await driver.write_bytes("sub/blob.bin", b"\x00\x01")
    assert (tmp_path / "sub" / "blob.bin").read_bytes() == b"\x00\x01"


async def test_read_bytes_missing_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        await _driver(tmp_path).read_bytes("nope.bin")


# --- path guard -------------------------------------------------------------


async def test_read_escape_raises(tmp_path):
    with pytest.raises(ValueError, match="outside the storage root"):
        await _driver(tmp_path).read_file("../escape.txt")


async def test_write_escape_raises(tmp_path):
    with pytest.raises(ValueError, match="outside the storage root"):
        await _driver(tmp_path).write_bytes("../escape.bin", b"x")


async def test_symlink_escape_raises(tmp_path):
    # A symlink inside the root pointing outside it must not be followable.
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("s")
    (root / "link").symlink_to(outside)
    driver = AsyncLocalDriver(root_path=str(root), create_dirs=True)

    with pytest.raises(ValueError, match="outside the storage root"):
        await driver.read_file("link/secret.txt")
    with pytest.raises(ValueError, match="outside the storage root"):
        await driver.write_bytes("link/new.bin", b"x")
    with pytest.raises(ValueError, match="outside the storage root"):
        await driver.delete_file("link/secret.txt")
    # The outside tree is untouched.
    assert (outside / "secret.txt").read_text() == "s"
    assert not (outside / "new.bin").exists()


async def test_sibling_prefix_escape_raises(tmp_path):
    # A sibling dir whose name merely starts with the root's name must NOT be reachable.
    root = tmp_path / "templates"
    root.mkdir()
    sibling = tmp_path / "templates_evil"
    sibling.mkdir()
    (sibling / "secret").write_text("x")
    driver = AsyncLocalDriver(root_path=str(root), create_dirs=True)

    with pytest.raises(ValueError, match="outside the storage root"):
        await driver.read_file("../templates_evil/secret")
    assert (sibling / "secret").exists()


# --- delete_file ------------------------------------------------------------


async def test_delete_file_removes_file(tmp_path):
    (tmp_path / "a.txt").write_text("hi")
    await _driver(tmp_path).delete_file("a.txt")
    assert not (tmp_path / "a.txt").exists()


async def test_delete_file_missing_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        await _driver(tmp_path).delete_file("nope.txt")


# --- list_recursive ---------------------------------------------------------


async def test_list_recursive_returns_relative_paths(tmp_path):
    (tmp_path / "a.txt").write_text("a")
    sub = tmp_path / "d"
    sub.mkdir()
    (sub / "b.txt").write_text("b")
    listed = sorted(await _driver(tmp_path).list_recursive())
    assert listed == ["a.txt", os.path.join("d", "b.txt")]


async def test_list_recursive_missing_root_returns_empty(tmp_path):
    driver = AsyncLocalDriver(root_path=str(tmp_path / "absent"), create_dirs=True)
    assert await driver.list_recursive() == []


async def test_list_recursive_of_a_directory_walks_only_its_subtree(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "d" / "e").mkdir(parents=True)
    (tmp_path / "d" / "b.txt").write_text("b")
    (tmp_path / "d" / "e" / "c.txt").write_text("c")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "x.txt").write_text("x")
    walked: list[str] = []
    real_walk = os.walk

    def _walk(top, *args, **kwargs):
        walked.append(str(top))
        return real_walk(top, *args, **kwargs)

    monkeypatch.setattr(driver_module.os, "walk", _walk)
    assert sorted(await _driver(tmp_path).list_recursive("d/")) == ["d/b.txt", "d/e/c.txt"]
    assert walked == [str((tmp_path / "d").resolve())]


@pytest.mark.parametrize("directory", ["absent", "a.txt"])
async def test_list_recursive_of_a_directory_holding_no_objects_is_empty(tmp_path, directory):
    (tmp_path / "a.txt").write_text("a")
    assert await _driver(tmp_path).list_recursive(directory) == []


async def test_list_recursive_refuses_a_directory_linked_outside_the_root(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "link").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="outside the storage root"):
        await _driver(root).list_recursive("link")


async def test_list_recursive_refuses_a_directory_linked_to_the_root(tmp_path):
    (tmp_path / "self").symlink_to(".")
    with pytest.raises(ValueError, match="resolves to the storage root"):
        await _driver(tmp_path).list_recursive("self")


@pytest.mark.parametrize("directory", ["/", ".", "d/..", "../outside", "d/../.."])
async def test_list_recursive_refuses_a_directory_path_at_or_above_the_root(tmp_path, directory):
    with pytest.raises(ValueError, match="A directory path is required"):
        await _driver(tmp_path).list_recursive(directory)


# --- file/directory id collisions + empty-parent pruning --------------------


async def test_delete_file_prunes_empty_parents(tmp_path):
    driver = _driver(tmp_path)
    await driver.write_file("a/b/c.txt", "x")
    await driver.delete_file("a/b/c.txt")
    # The file and every now-empty ancestor up to the root are gone; the root stays.
    assert not (tmp_path / "a" / "b").exists()
    assert not (tmp_path / "a").exists()
    assert tmp_path.exists()


async def test_delete_file_keeps_non_empty_parent(tmp_path):
    driver = _driver(tmp_path)
    await driver.write_file("a/b/c.txt", "x")
    await driver.write_file("a/keep.txt", "y")
    await driver.delete_file("a/b/c.txt")
    # "a/b" empties and is pruned, but "a" still holds a sibling and stays.
    assert not (tmp_path / "a" / "b").exists()
    assert (tmp_path / "a" / "keep.txt").read_text() == "y"


async def test_delete_file_of_a_store_making_no_directories_keeps_the_operator_s_directory(tmp_path):
    driver = _driver(tmp_path, create_dirs=False)
    (tmp_path / "a").mkdir()
    await driver.write_file("a/x.txt", "x")
    await driver.delete_file("a/x.txt")
    # The directory the operator made outlives its last file, and the next write under it lands.
    assert (tmp_path / "a").is_dir()
    await driver.write_file("a/y.txt", "y")
    assert (tmp_path / "a" / "y.txt").read_text() == "y"


async def test_upload_over_empty_leftover_directory_succeeds(tmp_path):
    driver = _driver(tmp_path)
    # An id left as an empty directory tree is free to become a file.
    (tmp_path / "a" / "b" / "c").mkdir(parents=True)
    await driver.write_file("a/b", "now a file")
    assert (tmp_path / "a" / "b").read_text() == "now a file"


async def test_upload_over_non_empty_directory_refused_with_ids(tmp_path):
    driver = _driver(tmp_path)
    await driver.write_file("a/b/c.txt", "c")
    await driver.write_file("a/b/d.txt", "d")
    with pytest.raises(driver_module.StoragePathConflictError) as exc:
        await driver.write_file("a/b", "cannot")
    assert exc.value.path == "a/b"
    assert exc.value.conflicts == ["a/b/c.txt", "a/b/d.txt"]


@pytest.mark.parametrize("create_dirs", [True, False], ids=["create-dirs", "no-create-dirs"])
async def test_upload_under_existing_file_id_refused(tmp_path, monkeypatch, create_dirs):
    await _driver(tmp_path).write_file("a/b", "a file")
    driver = _driver(tmp_path, create_dirs=create_dirs)
    passes = _passes_counted(monkeypatch, driver)

    with pytest.raises(driver_module.StoragePathConflictError) as exc:
        await _within_seconds(driver.write_file("a/b/c.txt", "nested"))

    assert exc.value.conflicts == ["a/b"]
    assert len(passes) == 1
    assert (tmp_path / "a" / "b").read_text() == "a file"


async def test_upload_under_non_regular_file_ancestor_refused(tmp_path, monkeypatch):
    driver = _driver(tmp_path)
    passes = _passes_counted(monkeypatch, driver)
    # A non-regular file (here a FIFO) is not a directory, so mkdir cannot descend
    # through it; the conflict must name that ancestor id, not guess a parent.
    os.mkfifo(tmp_path / "a")
    with pytest.raises(driver_module.StoragePathConflictError) as exc:
        await _within_seconds(driver.write_file("a/b/c", "nested"))
    assert exc.value.conflicts == ["a"]
    assert len(passes) == 1


_LOOPING_LINKS = {"a-loops": {"a": "a"}, "a-and-b-loop": {"a": "b", "b": "a"}}


@pytest.mark.parametrize("create_dirs", [True, False], ids=["create-dirs", "no-create-dirs"])
@pytest.mark.parametrize("links", list(_LOOPING_LINKS.values()), ids=list(_LOOPING_LINKS))
async def test_upload_under_a_looping_link_parent_refused_naming_it(tmp_path, monkeypatch, links, create_dirs):
    for name, points_to in links.items():
        os.symlink(points_to, tmp_path / name)
    driver = _driver(tmp_path, create_dirs=create_dirs)
    passes = _passes_counted(monkeypatch, driver)

    with pytest.raises(driver_module.StoragePathConflictError) as exc:
        await _within_seconds(driver.write_bytes("a/x", b"new"))

    assert exc.value.conflicts == ["a"]
    assert len(passes) == 1
    assert {p.name: os.readlink(p) for p in tmp_path.iterdir()} == links


async def test_upload_under_a_looping_link_grandparent_refused_naming_it(tmp_path, monkeypatch):
    os.symlink("a", tmp_path / "a")
    driver = _driver(tmp_path)
    passes = _passes_counted(monkeypatch, driver)

    with pytest.raises(driver_module.StoragePathConflictError) as exc:
        await _within_seconds(driver.write_bytes("a/b/x", b"new"))

    assert exc.value.conflicts == ["a"]
    assert len(passes) == 1
    assert {p.name: os.readlink(p) for p in tmp_path.iterdir()} == {"a": "a"}


async def test_upload_over_a_directory_holding_a_fifo_refused_naming_it(tmp_path, monkeypatch):
    driver = _driver(tmp_path)
    passes = _passes_counted(monkeypatch, driver)
    (tmp_path / "d").mkdir()
    os.mkfifo(tmp_path / "d" / "p")

    with pytest.raises(driver_module.StoragePathConflictError) as exc:
        await _within_seconds(driver.write_file("d", "x"))

    assert exc.value.conflicts == ["d/p"]
    assert len(passes) == 1
    assert (tmp_path / "d" / "p").exists()


# --- the root ---------------------------------------------------------------------

_ROOT_NOT_A_DIRECTORY = "the storage root is not a directory"


@pytest.mark.parametrize("create_dirs", [True, False], ids=["create-dirs", "no-create-dirs"])
@pytest.mark.parametrize("path", ["x", "d/x"])
async def test_a_write_into_a_root_that_is_a_file_is_refused_as_the_configuration_s_error(
    tmp_path, monkeypatch, path, create_dirs
):
    (tmp_path / "root").write_bytes(b"a file")
    driver = AsyncLocalDriver(root_path=str(tmp_path / "root"), create_dirs=create_dirs)
    passes = _passes_counted(monkeypatch, driver)

    with pytest.raises(RuntimeError) as exc:
        await _within_seconds(driver.write_bytes(path, b"new"))

    assert str(exc.value) == _ROOT_NOT_A_DIRECTORY
    assert len(passes) == 1
    assert [p.name for p in tmp_path.iterdir()] == ["root"]
    assert (tmp_path / "root").read_bytes() == b"a file"


@pytest.mark.parametrize("create_dirs", [True, False], ids=["create-dirs", "no-create-dirs"])
async def test_a_write_into_a_root_under_a_file_is_refused_as_the_configuration_s_error(
    tmp_path, monkeypatch, create_dirs
):
    (tmp_path / "f").write_bytes(b"a file")
    driver = AsyncLocalDriver(root_path=str(tmp_path / "f" / "root"), create_dirs=create_dirs)
    passes = _passes_counted(monkeypatch, driver)

    with pytest.raises(RuntimeError) as exc:
        await _within_seconds(driver.write_bytes("x", b"new"))

    assert str(exc.value) == _ROOT_NOT_A_DIRECTORY
    assert len(passes) == 1
    assert (tmp_path / "f").read_bytes() == b"a file"


@pytest.mark.parametrize("create_dirs", [True, False], ids=["create-dirs", "no-create-dirs"])
@pytest.mark.parametrize("root_path", ["loop", "loop/root"], ids=["the-root-loops", "the-root-under-a-loop"])
async def test_a_write_into_a_root_that_is_or_lies_under_a_looping_link_is_refused_as_the_configuration_s_error(
    tmp_path, monkeypatch, root_path, create_dirs
):
    os.symlink("loop", tmp_path / "loop")
    driver = AsyncLocalDriver(root_path=str(tmp_path / root_path), create_dirs=create_dirs)
    passes = _passes_counted(monkeypatch, driver)

    with pytest.raises(RuntimeError) as exc:
        await _within_seconds(driver.write_bytes("x", b"new"))

    assert str(exc.value) == _ROOT_NOT_A_DIRECTORY
    assert len(passes) == 1
    assert [p.name for p in tmp_path.iterdir()] == ["loop"]
    assert os.readlink(tmp_path / "loop") == "loop"


def _plant_a_file_at_the_root(root: Path) -> None:
    root.parent.mkdir()
    root.write_bytes(b"a file")


def _plant_a_file_at_the_root_s_parent(root: Path) -> None:
    root.parent.write_bytes(b"a file")


def _plant_a_looping_link_at_the_root_s_parent(root: Path) -> None:
    os.symlink(root.parent.name, root.parent)


@pytest.mark.parametrize(
    ("plant", "cause_errno"),
    [
        (_plant_a_file_at_the_root, errno.EEXIST),
        (_plant_a_file_at_the_root_s_parent, errno.ENOTDIR),
        (_plant_a_looping_link_at_the_root_s_parent, errno.ELOOP),
    ],
    ids=["a-file-at-the-root", "the-root-s-parent-a-file", "the-root-s-parent-a-looping-link"],
)
async def test_a_missing_root_that_cannot_be_made_is_refused_as_the_configuration_s_error(
    tmp_path, monkeypatch, plant, cause_errno
):
    root = tmp_path / "p" / "root"
    driver = AsyncLocalDriver(root_path=str(root), create_dirs=True)
    passes = _passes_counted(monkeypatch, driver)
    real_makedirs = os.makedirs

    def _planted_first(name: Any, *args: Any, **kwargs: Any) -> None:
        plant(Path(name))
        real_makedirs(name, *args, **kwargs)

    monkeypatch.setattr(driver_module.os, "makedirs", _planted_first)

    with pytest.raises(RuntimeError) as exc:
        await _within_seconds(driver.write_bytes("x", b"new"))

    assert str(exc.value) == _ROOT_NOT_A_DIRECTORY
    assert isinstance(exc.value.__cause__, OSError)
    assert exc.value.__cause__.errno == cause_errno
    assert len(passes) == 1
    assert [p.name for p in tmp_path.iterdir()] == ["p"]


async def test_a_write_into_a_missing_root_without_create_dirs_is_refused_as_the_configuration_s_error(
    tmp_path, monkeypatch
):
    driver = AsyncLocalDriver(root_path=str(tmp_path / "root"), create_dirs=False)
    passes = _passes_counted(monkeypatch, driver)

    with pytest.raises(RuntimeError) as exc:
        await _within_seconds(driver.write_bytes("x", b"new"))

    assert str(exc.value) == "the storage root does not exist and the store does not create directories"
    assert len(passes) == 1
    assert list(tmp_path.iterdir()) == []


async def test_a_write_into_a_missing_root_makes_it_where_create_dirs_is_set(tmp_path):
    root = tmp_path / "a" / "root"

    await AsyncLocalDriver(root_path=str(root), create_dirs=True).write_bytes("d/x", b"new")

    assert (root / "d" / "x").read_bytes() == b"new"
    assert _partial_files(root) == []


# --- each system call of a pass that finds the tree changed under it ----------------


async def test_a_parent_another_writer_makes_before_its_mkdir_is_taken_as_made(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    driver = _driver(tmp_path)
    passes = _passes_counted(monkeypatch, driver)

    def _made_by_another_writer() -> None:
        (root / "nested").mkdir()
        raise FileExistsError(errno.EEXIST, "File exists", str(root / "nested"))

    fired = _tree_changes_at_first_call(monkeypatch, "mkdir", root / "nested", passes, _made_by_another_writer)

    await driver.write_file("nested/a.txt", "x")

    assert fired
    assert (root / "nested" / "a.txt").read_text() == "x"
    assert len(passes) == 2


async def test_a_file_another_writer_lands_at_a_parent_before_its_mkdir_is_refused_naming_it(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    driver = _driver(tmp_path)
    passes = _passes_counted(monkeypatch, driver)

    def _landed_by_another_writer() -> None:
        (root / "nested").write_bytes(b"another object")
        raise FileExistsError(errno.EEXIST, "File exists", str(root / "nested"))

    _tree_changes_at_first_call(monkeypatch, "mkdir", root / "nested", passes, _landed_by_another_writer)

    with pytest.raises(driver_module.StoragePathConflictError) as exc:
        await driver.write_file("nested/a.txt", "x")

    assert exc.value.conflicts == ["nested"]
    assert (root / "nested").read_bytes() == b"another object"
    assert len(passes) == 2


async def test_a_grandparent_pruned_between_two_mkdirs_is_made_again(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    driver = _driver(tmp_path)
    passes = _passes_counted(monkeypatch, driver)
    fired = _tree_changes_at_first_call(monkeypatch, "mkdir", root / "g" / "p", passes, (root / "g").rmdir)

    await driver.write_bytes("g/p/x.bin", b"new")

    assert fired
    assert (root / "g" / "p" / "x.bin").read_bytes() == b"new"
    assert len(passes) == 2
    assert _partial_files(root) == []


def _turn_a_file(directory: Path) -> None:
    directory.rmdir()
    directory.write_bytes(b"a file")


def _turn_a_looping_link(directory: Path) -> None:
    directory.rmdir()
    os.symlink(directory.name, directory)


def _still_planted(entry: Path) -> bool:
    """Whether ``entry`` is still what ``_turn_a_file`` or ``_turn_a_looping_link`` left there."""
    if entry.is_symlink():
        return os.readlink(entry) == entry.name
    return entry.read_bytes() == b"a file"


_TURNS_NO_DIRECTORY = pytest.mark.parametrize(
    "turn", [_turn_a_file, _turn_a_looping_link], ids=["turns-a-file", "turns-a-looping-link"]
)


@_TURNS_NO_DIRECTORY
async def test_an_ancestor_that_turns_no_directory_before_the_mkdir_below_it_is_refused_naming_it(
    tmp_path, monkeypatch, turn
):
    root = tmp_path.resolve()
    (root / "g").mkdir()
    driver = _driver(tmp_path)
    passes = _passes_counted(monkeypatch, driver)
    _tree_changes_at_first_call(monkeypatch, "mkdir", root / "g" / "p", passes, lambda: turn(root / "g"))

    with pytest.raises(driver_module.StoragePathConflictError) as exc:
        await driver.write_bytes("g/p/x.bin", b"new")

    assert exc.value.conflicts == ["g"]
    assert _still_planted(root / "g")
    assert len(passes) == 2


async def test_an_ancestor_turned_a_looping_link_before_the_read_below_it_ends_the_pass_and_the_next_names_it(
    tmp_path, monkeypatch
):
    root = tmp_path.resolve()
    (root / "g").mkdir()
    driver = _driver(tmp_path)
    passes = _passes_counted(monkeypatch, driver)
    fired = _tree_changes_at_first_call(
        monkeypatch, "lstat", root / "g" / "p", passes, lambda: _turn_a_looping_link(root / "g")
    )

    with pytest.raises(driver_module.StoragePathConflictError) as exc:
        await _within_seconds(driver.write_bytes("g/p/x.bin", b"new"))

    assert fired
    assert exc.value.conflicts == ["g"]
    assert _still_planted(root / "g")
    assert len(passes) == 2


async def test_an_ancestor_read_under_a_file_ends_the_pass_and_the_next_pass_decides(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    driver = _driver(tmp_path)
    passes = _passes_counted(monkeypatch, driver)

    def _under_a_file() -> None:
        raise NotADirectoryError(errno.ENOTDIR, "Not a directory", str(root / "g"))

    fired = _tree_changes_at_first_call(monkeypatch, "lstat", root / "g", passes, _under_a_file)

    await driver.write_bytes("g/p/x.bin", b"new")

    assert fired
    assert (root / "g" / "p" / "x.bin").read_bytes() == b"new"
    assert len(passes) == 2


@_TURNS_NO_DIRECTORY
async def test_a_target_read_under_a_parent_turned_no_directory_is_refused_naming_the_parent(
    tmp_path, monkeypatch, turn
):
    root = tmp_path.resolve()
    (root / "d").mkdir()
    driver = _driver(tmp_path)
    passes = _passes_counted(monkeypatch, driver)
    _tree_changes_at_first_call(monkeypatch, "lstat", root / "d" / "x", passes, lambda: turn(root / "d"))

    with pytest.raises(driver_module.StoragePathConflictError) as exc:
        await driver.write_bytes("d/x", b"new")

    assert exc.value.conflicts == ["d"]
    assert _still_planted(root / "d")
    assert len(passes) == 2


async def test_an_empty_leftover_directory_gone_when_scanned_leaves_the_id_free(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    (root / "a" / "b").mkdir(parents=True)
    driver = _driver(tmp_path)
    passes = _passes_counted(monkeypatch, driver)
    fired = _tree_changes_at_first_call(monkeypatch, "scandir", root / "a" / "b", passes, (root / "a" / "b").rmdir)

    await driver.write_bytes("a/b", b"new")

    assert fired
    assert (root / "a" / "b").read_bytes() == b"new"
    assert len(passes) == 2


async def test_an_empty_leftover_directory_turned_a_looping_link_before_its_scan_is_replaced(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    (root / "d").mkdir()
    driver = _driver(tmp_path)
    passes = _passes_counted(monkeypatch, driver)
    fired = _tree_changes_at_first_call(
        monkeypatch, "scandir", root / "d", passes, lambda: _turn_a_looping_link(root / "d")
    )

    await _within_seconds(driver.write_bytes("d", b"new"))

    assert fired
    assert not (root / "d").is_symlink()
    assert (root / "d").read_bytes() == b"new"
    assert _partial_files(root) == []
    assert len(passes) == 2


async def test_an_empty_leftover_directory_another_writer_of_the_id_removes_first_is_taken_as_removed(
    tmp_path, monkeypatch
):
    root = tmp_path.resolve()
    (root / "d").mkdir()
    driver = _driver(tmp_path)
    passes = _passes_counted(monkeypatch, driver)
    fired = _tree_changes_at_first_call(monkeypatch, "rmdir", root / "d", passes, lambda: os.rmdir(root / "d"))

    await driver.write_bytes("d", b"new")

    assert fired
    assert (root / "d").read_bytes() == b"new"
    assert len(passes) == 1


async def test_a_file_racing_into_an_empty_leftover_directory_survives_and_is_named(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    empty = root / "a" / "b"
    empty.mkdir(parents=True)
    driver = _driver(tmp_path)
    passes = _passes_counted(monkeypatch, driver)
    _tree_changes_at_first_call(
        monkeypatch, "rmdir", empty, passes, lambda: (empty / "raced.txt").write_text("survivor")
    )

    with pytest.raises(driver_module.StoragePathConflictError) as exc:
        await driver.write_file("a/b", "would clobber the racer")

    # rmdir refuses the now-non-empty directory, so the raced-in file is intact.
    assert exc.value.conflicts == ["a/b/raced.txt"]
    assert (empty / "raced.txt").read_text() == "survivor"
    assert empty.is_dir()
    assert len(passes) == 2


async def test_an_empty_leftover_directory_turned_a_file_before_its_rmdir_is_replaced(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    (root / "d").mkdir()
    driver = _driver(tmp_path)
    passes = _passes_counted(monkeypatch, driver)

    def _becomes_a_file() -> None:
        os.rmdir(root / "d")
        (root / "d").write_bytes(b"another object")

    _tree_changes_at_first_call(monkeypatch, "rmdir", root / "d", passes, _becomes_a_file)

    await driver.write_bytes("d", b"new")

    assert (root / "d").read_bytes() == b"new"
    assert len(passes) == 2


async def test_a_leftover_directory_tree_turned_a_looping_link_before_its_rmdir_is_replaced(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    (root / "d" / "e").mkdir(parents=True)
    driver = _driver(tmp_path)
    passes = _passes_counted(monkeypatch, driver)

    def _becomes_a_looping_link() -> None:
        os.rmdir(root / "d" / "e")
        _turn_a_looping_link(root / "d")

    fired = _tree_changes_at_first_call(monkeypatch, "rmdir", root / "d" / "e", passes, _becomes_a_looping_link)

    await _within_seconds(driver.write_bytes("d", b"new"))

    assert fired
    assert not (root / "d").is_symlink()
    assert (root / "d").read_bytes() == b"new"
    assert _partial_files(root) == []
    assert len(passes) == 2


#: Each system call of a pass: its name, the entry it reads (from the root), the id written and
#: the directories standing before the write.
_PREPARE_CALLS = {
    "the-root-s-stat": ("stat", ".", "x", ["."]),
    "the-root-s-makedirs": ("makedirs", ".", "x", []),
    "the-parent-s-stat": ("stat", "d", "d/x", [".", "d"]),
    "an-ancestor-s-lstat": ("lstat", "g", "g/p/x", ["."]),
    "a-missing-parent-s-mkdir": ("mkdir", "g", "g/x", ["."]),
    "the-target-s-lstat": ("lstat", "x", "x", ["."]),
    "the-target-s-scan": ("scandir", "d", "d", [".", "d"]),
    "the-target-s-rmdir": ("rmdir", "d", "d", [".", "d"]),
}


@pytest.mark.parametrize(
    ("call", "entry", "path", "directories"), list(_PREPARE_CALLS.values()), ids=list(_PREPARE_CALLS)
)
async def test_an_environment_error_at_a_system_call_of_the_pass_raises_as_it_is(
    tmp_path, monkeypatch, call, entry, path, directories
):
    root = tmp_path.resolve() / "root"
    for directory in directories:
        (root / directory).mkdir(exist_ok=True)
    before = sorted(tmp_path.rglob("*"))
    driver = AsyncLocalDriver(root_path=str(root), create_dirs=True)
    passes = _passes_counted(monkeypatch, driver)
    at = root / entry

    def _not_permitted() -> None:
        raise PermissionError(errno.EACCES, "Permission denied", str(at))

    fired = _tree_changes_at_first_call(monkeypatch, call, at, passes, _not_permitted)

    with pytest.raises(PermissionError) as exc:
        await _within_seconds(driver.write_bytes(path, b"new"))

    assert fired
    assert exc.value.filename == str(at)
    assert len(passes) == 1
    assert sorted(tmp_path.rglob("*")) == before


async def test_upload_resolving_to_root_refused(tmp_path):
    driver = _driver(tmp_path)
    # An id resolving to the store root must never trigger a root removal.
    with pytest.raises(ValueError, match="storage root"):
        await driver.write_file(".", "x")
    assert tmp_path.exists()


# --- stat_size / read_range ---------------------------------------------------


async def test_stat_size_answers_the_byte_size(tmp_path):
    (tmp_path / "blob.bin").write_bytes(b"0123456789")
    assert await _driver(tmp_path).stat_size("blob.bin") == 10


async def test_stat_size_missing_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        await _driver(tmp_path).stat_size("nope.bin")


async def test_read_range_reads_from_start(tmp_path):
    (tmp_path / "blob.bin").write_bytes(b"0123456789")
    driver = _driver(tmp_path)
    assert await driver.read_range("blob.bin", 2, 3) == b"234"
    assert await driver.read_range("blob.bin", 8, 10) == b"89"
    assert await driver.read_range("blob.bin", 12, 4) == b""


async def test_read_range_missing_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        await _driver(tmp_path).read_range("nope.bin", 0, 4)


async def test_read_range_escape_raises(tmp_path):
    with pytest.raises(ValueError, match="outside the storage root"):
        await _driver(tmp_path).read_range("../escape.bin", 0, 4)


# --- a listing over a folder that cannot be read --------------------------------


def _scandir_first_does(monkeypatch, at: Path, act: Callable[[], None]) -> None:
    """Patch ``os.scandir`` to run ``act`` before its call on ``at``, then call through."""
    real_scandir = os.scandir

    def _scandir(entry: Any) -> Any:
        # ``shutil.rmtree`` scans an open directory's descriptor.
        if not isinstance(entry, int) and Path(entry) == at:
            act()
        return real_scandir(entry)

    monkeypatch.setattr(driver_module.os, "scandir", _scandir)


@pytest.mark.parametrize("directory", [None, "d", "d/e"])
async def test_a_listing_over_a_folder_that_cannot_be_read_raises_its_error(tmp_path, monkeypatch, directory):
    root = tmp_path.resolve()
    (root / "d" / "e").mkdir(parents=True)
    (root / "a.txt").write_text("a")
    (root / "d" / "e" / "b.txt").write_text("b")

    def _not_permitted() -> None:
        raise PermissionError(errno.EACCES, "Permission denied", str(root / "d" / "e"))

    _scandir_first_does(monkeypatch, root / "d" / "e", _not_permitted)

    with pytest.raises(PermissionError) as exc:
        await _driver(root).list_recursive(directory)
    assert exc.value.filename == str(root / "d" / "e")


async def test_a_folder_removed_during_the_listing_holds_nothing(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    (root / "d").mkdir()
    (root / "a.txt").write_text("a")
    (root / "d" / "b.txt").write_text("b")
    _scandir_first_does(monkeypatch, root / "d", lambda: shutil.rmtree(root / "d"))

    assert await _driver(root).list_recursive() == ["a.txt"]


# --- a path that is no regular file is no object ------------------------------

_READS_AND_DELETE = {
    "read_file": lambda driver, path: driver.read_file(path),
    "read_bytes": lambda driver, path: driver.read_bytes(path),
    "read_range": lambda driver, path: driver.read_range(path, 0, 4),
    "stat_size": lambda driver, path: driver.stat_size(path),
    "delete_file": lambda driver, path: driver.delete_file(path),
}


@pytest.mark.parametrize("method", list(_READS_AND_DELETE), ids=list(_READS_AND_DELETE))
@pytest.mark.parametrize(
    "path",
    ["jq", "a.txt/x", "a/x", "t"],
    ids=["a-directory", "under-a-file", "under-a-looping-link", "a-looping-link"],
)
async def test_a_path_that_is_no_regular_file_is_no_object(tmp_path, method, path):
    (tmp_path / "jq").mkdir()
    (tmp_path / "jq" / "fetch.jq").write_text(".items")
    (tmp_path / "a.txt").write_text("a")
    os.symlink("a", tmp_path / "a")
    os.symlink("t", tmp_path / "t")

    with pytest.raises(FileNotFoundError, match=f"^Object not found: {path}$"):
        await _READS_AND_DELETE[method](_driver(tmp_path), path)
    assert (tmp_path / "jq" / "fetch.jq").read_text() == ".items"
    assert (tmp_path / "a.txt").read_text() == "a"
    assert os.readlink(tmp_path / "a") == "a"
    assert os.readlink(tmp_path / "t") == "t"


@pytest.mark.parametrize("method", list(_READS_AND_DELETE), ids=list(_READS_AND_DELETE))
async def test_an_environment_error_reading_an_object_raises_as_it_is(tmp_path, monkeypatch, method):
    target = tmp_path.resolve() / "a.bin"
    target.write_bytes(b"obj")
    real_stat = os.stat

    def _not_permitted_at_the_object(entry: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(entry) == target:
            raise PermissionError(errno.EACCES, "Permission denied", str(target))
        return real_stat(entry, *args, **kwargs)

    monkeypatch.setattr(driver_module.os, "stat", _not_permitted_at_the_object)

    with pytest.raises(PermissionError) as exc:
        await _READS_AND_DELETE[method](_driver(tmp_path), "a.bin")

    assert exc.value.filename == str(target)
    assert target.read_bytes() == b"obj"


# --- a name too long for the filesystem -------------------------------------------

_EVERY_CALL = {
    **_READS_AND_DELETE,
    "write_file": lambda driver, path: driver.write_file(path, "x"),
    "write_bytes": lambda driver, path: driver.write_bytes(path, b"x"),
    "list_recursive": lambda driver, path: driver.list_recursive(path),
}


@pytest.mark.parametrize("method", list(_EVERY_CALL), ids=list(_EVERY_CALL))
@pytest.mark.parametrize("path", ["א" * 130, "new/" + "א" * 130, "א" * 130 + "/a.txt"], ids=["name", "in", "above"])
async def test_a_name_too_long_for_the_filesystem_is_refused_naming_the_path(tmp_path, method, path):
    (tmp_path / "new").mkdir()

    with pytest.raises(ValueError, match=f"{path}.*too long") as exc:
        await _EVERY_CALL[method](_driver(tmp_path), path)
    assert str(tmp_path) not in str(exc.value)


# --- a write replaces its object whole ------------------------------------------

_OLD = b"o" * 65536
_NEW = b"n" * 65536


def _partial_files(root) -> list[str]:
    partial = root / driver_module.PARTIAL_UPLOADS_DIRECTORY
    return sorted(p.name for p in partial.iterdir()) if partial.exists() else []


@pytest.mark.parametrize(
    "write",
    [
        lambda driver: driver.write_bytes("d/a.bin", b"new"),
        lambda driver: driver.write_file("d/a.bin", "new"),
    ],
    ids=["write_bytes", "write_file"],
)
async def test_a_write_lands_its_object_and_leaves_no_partial_file(tmp_path, write):
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "a.bin").write_bytes(b"old")

    await write(_driver(tmp_path))

    assert (tmp_path / "d" / "a.bin").read_bytes() == b"new"
    assert _partial_files(tmp_path) == []


class _FailingWrite:
    async def write(self, _data: bytes) -> int:
        raise OSError("the disk is full")


async def test_a_write_that_fails_midway_leaves_the_object_as_it_stood(tmp_path, monkeypatch):
    (tmp_path / "a.bin").write_bytes(b"old")
    real_open = driver_module.aiofiles.open

    @asynccontextmanager
    async def _open_then_fail(file: Any, mode: Any = "r", **kwargs: Any) -> AsyncIterator[_FailingWrite]:
        async with real_open(file, mode, **kwargs):
            yield _FailingWrite()

    monkeypatch.setattr(driver_module.aiofiles, "open", _open_then_fail)

    with pytest.raises(OSError, match="the disk is full"):
        await _driver(tmp_path).write_bytes("a.bin", b"new")
    assert (tmp_path / "a.bin").read_bytes() == b"old"
    assert _partial_files(tmp_path) == []


async def test_a_write_whose_replace_fails_leaves_the_object_as_it_stood(tmp_path, monkeypatch):
    (tmp_path / "a.bin").write_bytes(b"old")

    def _replace_fails(_src, _dst):
        raise OSError("the rename failed")

    monkeypatch.setattr(driver_module.os, "replace", _replace_fails)

    with pytest.raises(OSError, match="the rename failed"):
        await _driver(tmp_path).write_bytes("a.bin", b"new")
    assert (tmp_path / "a.bin").read_bytes() == b"old"
    assert _partial_files(tmp_path) == []


async def test_a_partial_file_that_cannot_be_removed_raises_its_removal_error_from_the_write_s(tmp_path, monkeypatch):
    (tmp_path / "a.bin").write_bytes(b"old")

    def _replace_fails(_src, _dst):
        raise OSError("the rename failed")

    def _unlink_fails(self, missing_ok=False):
        raise PermissionError("the partial file is held")

    monkeypatch.setattr(driver_module.os, "replace", _replace_fails)
    monkeypatch.setattr(driver_module.Path, "unlink", _unlink_fails)

    with pytest.raises(PermissionError, match="the partial file is held") as caught:
        await _driver(tmp_path).write_bytes("a.bin", b"new")
    assert str(caught.value.__cause__) == "the rename failed"
    assert (tmp_path / "a.bin").read_bytes() == b"old"


@pytest.mark.parametrize(("rename_first", "after"), [(False, b"old"), (True, b"new")], ids=["before", "after"])
async def test_a_write_cancelled_around_its_rename_leaves_one_object_whole_and_no_partial_file(
    tmp_path, monkeypatch, rename_first, after
):
    (tmp_path / "a.bin").write_bytes(b"old")
    real_replace = os.replace
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def _replace_then_block(src, dst):
        try:
            if rename_first:
                real_replace(src, dst)
            entered.set()
            release.wait(10)
            if not rename_first:
                real_replace(src, dst)
        finally:
            finished.set()

    monkeypatch.setattr(driver_module.os, "replace", _replace_then_block)

    task = asyncio.create_task(_driver(tmp_path).write_bytes("a.bin", b"new"))
    assert await asyncio.to_thread(entered.wait, 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    assert await asyncio.to_thread(finished.wait, 10)

    assert (tmp_path / "a.bin").read_bytes() == after
    assert _partial_files(tmp_path) == []


# --- a write placed while the tree changes under it ------------------------------


def _change_tree_at_first_rename(monkeypatch, change: Callable[[Path, Path], None]) -> list[Path]:
    """Patch the rename to run ``change(partial, target)`` before its first call; answer the targets renamed to."""
    real_replace = os.replace
    targets: list[Path] = []

    def _replace(src, dst):
        targets.append(Path(dst))
        if len(targets) == 1:
            change(Path(src), Path(dst))
        real_replace(src, dst)

    monkeypatch.setattr(driver_module.os, "replace", _replace)
    return targets


async def test_a_write_whose_parent_is_pruned_before_its_rename_lands(tmp_path, monkeypatch):
    renames = _change_tree_at_first_rename(monkeypatch, lambda _partial, target: target.parent.rmdir())

    await _driver(tmp_path).write_bytes("r/d/b.bin", b"new")

    assert (tmp_path / "r" / "d" / "b.bin").read_bytes() == b"new"
    assert len(renames) == 2
    assert _partial_files(tmp_path) == []


async def test_a_write_whose_parent_is_pruned_before_its_rename_without_create_dirs_is_refused_naming_it(
    tmp_path, monkeypatch
):
    (tmp_path / "r" / "d").mkdir(parents=True)
    renames = _change_tree_at_first_rename(monkeypatch, lambda _partial, target: target.parent.rmdir())

    with pytest.raises(ValueError, match=f"^{re.escape(_MISSING_PARENT.format('r/d/b.bin'))}$"):
        await _driver(tmp_path, create_dirs=False).write_bytes("r/d/b.bin", b"new")

    assert len(renames) == 1
    assert _partial_files(tmp_path) == []


@_TURNS_NO_DIRECTORY
@pytest.mark.parametrize("create_dirs", [True, False], ids=["create-dirs", "no-create-dirs"])
async def test_a_write_whose_parent_turns_no_directory_before_its_rename_is_refused_naming_it(
    tmp_path, monkeypatch, create_dirs, turn
):
    (tmp_path / "r" / "d").mkdir(parents=True)
    _change_tree_at_first_rename(monkeypatch, lambda _partial, target: turn(target.parent))

    with pytest.raises(driver_module.StoragePathConflictError) as exc:
        await _within_seconds(_driver(tmp_path, create_dirs=create_dirs).write_bytes("r/d/b.bin", b"new"))

    assert exc.value.path == "r/d/b.bin"
    assert exc.value.conflicts == ["r/d"]
    assert _still_planted(tmp_path / "r" / "d")
    assert _partial_files(tmp_path) == []


@pytest.mark.parametrize("create_dirs", [True, False], ids=["create-dirs", "no-create-dirs"])
async def test_a_write_whose_target_turns_a_directory_holding_an_object_is_refused_naming_it(
    tmp_path, monkeypatch, create_dirs
):
    def _target_becomes_a_directory(_partial: Path, target: Path) -> None:
        target.mkdir()
        (target / "x").write_bytes(b"x")

    (tmp_path / "d").mkdir()
    _change_tree_at_first_rename(monkeypatch, _target_becomes_a_directory)

    with pytest.raises(driver_module.StoragePathConflictError) as exc:
        await _driver(tmp_path, create_dirs=create_dirs).write_bytes("d/b", b"new")

    assert exc.value.conflicts == ["d/b/x"]
    assert (tmp_path / "d" / "b" / "x").read_bytes() == b"x"
    assert _partial_files(tmp_path) == []


async def test_a_write_whose_partial_file_is_gone_at_its_rename_raises_without_preparing_again(tmp_path, monkeypatch):
    (tmp_path / "a.bin").write_bytes(b"old")
    driver = _driver(tmp_path)
    real_prepare = driver._prepare_write_target
    prepared: list[str] = []

    def _counted_prepare(path: str) -> Any:
        prepared.append(path)
        return real_prepare(path)

    monkeypatch.setattr(driver, "_prepare_write_target", _counted_prepare)
    _change_tree_at_first_rename(monkeypatch, lambda partial, _target: partial.unlink())

    with pytest.raises(FileNotFoundError):
        await driver.write_bytes("a.bin", b"new")

    assert prepared == ["a.bin"]
    assert (tmp_path / "a.bin").read_bytes() == b"old"
    assert _partial_files(tmp_path) == []


async def test_writes_beside_deletes_of_their_directory_s_last_other_object_all_land(tmp_path):
    driver = _driver(tmp_path)
    failures: list[str] = []
    for i in range(300):
        await driver.write_bytes("r/d/a.txt", b"a")
        written, _ = await asyncio.gather(
            driver.write_bytes(f"r/d/b{i}.bin", b"b" * 100), driver.delete_file("r/d/a.txt"), return_exceptions=True
        )
        if written is not None:
            failures.append(repr(written))
            continue
        assert (tmp_path / "r" / "d" / f"b{i}.bin").read_bytes() == b"b" * 100
        assert not (tmp_path / "r" / "d" / "a.txt").exists()
        await driver.delete_file(f"r/d/b{i}.bin")

    assert failures == []
    assert _partial_files(tmp_path) == []


async def test_two_writes_colliding_in_the_id_space_end_one_landed_and_one_refused_naming_it(tmp_path):
    driver = _driver(tmp_path)
    ends: list[str] = []
    for _ in range(300):
        shutil.rmtree(tmp_path / "d", ignore_errors=True)
        results = await asyncio.gather(
            driver.write_bytes("d", b"z"), driver.write_bytes("d/x", b"z"), return_exceptions=True
        )
        landed = [path for path, result in zip(("d", "d/x"), results, strict=True) if result is None]
        refused = [r for r in results if isinstance(r, driver_module.StoragePathConflictError)]
        if len(landed) == 1 and len(refused) == 1 and refused[0].conflicts == landed:
            continue
        ends.append(repr(results))

    assert ends == []
    assert _partial_files(tmp_path) == []


async def test_writes_two_levels_below_a_directory_whose_last_two_objects_are_deleted_at_once_all_land(tmp_path):
    driver = _driver(tmp_path)
    failures: list[str] = []
    for i in range(300):
        await driver.write_bytes(f"r{i}/d/a.txt", b"a")
        await driver.write_bytes(f"r{i}/d/b.txt", b"b")
        results = await asyncio.gather(
            driver.delete_file(f"r{i}/d/a.txt"),
            driver.delete_file(f"r{i}/d/b.txt"),
            driver.write_bytes(f"r{i}/d/e/f/x.bin", b"new"),
            return_exceptions=True,
        )
        if results != [None, None, None]:
            failures.append(repr(results))
            continue
        assert (tmp_path / f"r{i}" / "d" / "e" / "f" / "x.bin").read_bytes() == b"new"

    assert failures == []
    assert _partial_files(tmp_path) == []


async def test_two_writes_colliding_in_the_id_space_without_create_dirs_end_landed_or_refused_naming_the_id(tmp_path):
    driver = _driver(tmp_path, create_dirs=False)
    ends: list[str] = []
    for i in range(300):
        (tmp_path / f"r{i}" / "d").mkdir(parents=True)
        ids = (f"r{i}/d", f"r{i}/d/x")
        results = await asyncio.gather(
            driver.write_bytes(ids[0], b"z"), driver.write_bytes(ids[1], b"z"), return_exceptions=True
        )
        for n, result in enumerate(results):
            other_landed = results[1 - n] is None
            if result is None:
                continue
            if isinstance(result, driver_module.StoragePathConflictError):
                if result.conflicts == [ids[1 - n]] and other_landed:
                    continue
            elif isinstance(result, ValueError) and str(result) == _MISSING_PARENT.format(ids[1]):
                continue
            ends.append(repr(results))

    assert ends == []
    assert _partial_files(tmp_path) == []


async def test_two_writes_of_one_id_over_an_empty_leftover_directory_both_land(tmp_path):
    driver = _driver(tmp_path)
    ends: list[str] = []
    for i in range(300):
        (tmp_path / f"r{i}" / "d").mkdir(parents=True)
        results = await asyncio.gather(
            driver.write_bytes(f"r{i}/d", b"1"), driver.write_bytes(f"r{i}/d", b"2"), return_exceptions=True
        )
        if results != [None, None] or (tmp_path / f"r{i}" / "d").read_bytes() not in (b"1", b"2"):
            ends.append(repr(results))

    assert ends == []
    assert _partial_files(tmp_path) == []


async def test_readers_during_writes_read_the_old_or_the_new_object_whole(tmp_path):
    driver = _driver(tmp_path)
    await driver.write_bytes("a.bin", _OLD)
    writing = True
    reads: list[bytes] = []

    async def _writer() -> None:
        nonlocal writing
        for i in range(200):
            await driver.write_bytes("a.bin", _NEW if i % 2 else _OLD)
        writing = False

    async def _reader() -> None:
        while writing:
            reads.append(await driver.read_bytes("a.bin"))

    await asyncio.gather(_writer(), _reader(), _reader())

    assert reads
    assert [len(data) for data in reads if data not in (_OLD, _NEW)] == []


# --- the store's own directory of partial uploads ------------------------------

_PARTIAL_KEY = f"{driver_module.PARTIAL_UPLOADS_DIRECTORY}/stale"

_EVERY_PATH_METHOD = {
    "read_file": lambda driver, path: driver.read_file(path),
    "read_bytes": lambda driver, path: driver.read_bytes(path),
    "read_range": lambda driver, path: driver.read_range(path, 0, 4),
    "stat_size": lambda driver, path: driver.stat_size(path),
    "write_file": lambda driver, path: driver.write_file(path, "x"),
    "write_bytes": lambda driver, path: driver.write_bytes(path, b"x"),
    "delete_file": lambda driver, path: driver.delete_file(path),
    "list_recursive": lambda driver, path: driver.list_recursive(path),
}


_PATHS_IN_THE_STORE_S_OWN_DIRECTORY = {
    "the-directory": driver_module.PARTIAL_UPLOADS_DIRECTORY,
    "under-it": _PARTIAL_KEY,
    "resolving-under-it": f"d/../{_PARTIAL_KEY}",
}


# A ``..`` directory is refused by the contract's ``directory_prefix`` before the driver lists it.
@pytest.mark.parametrize(
    ("path", "method"),
    [
        pytest.param(path, method, id=f"{path_id}-{method}")
        for path_id, path in _PATHS_IN_THE_STORE_S_OWN_DIRECTORY.items()
        for method in _EVERY_PATH_METHOD
        if (path_id, method) != ("resolving-under-it", "list_recursive")
    ],
)
async def test_a_path_in_the_store_s_own_directory_is_refused(tmp_path, path, method):
    (tmp_path / driver_module.PARTIAL_UPLOADS_DIRECTORY).mkdir()
    (tmp_path / _PARTIAL_KEY).write_bytes(b"stale")

    with pytest.raises(ValueError, match="the storage's own directory of partial uploads"):
        await _EVERY_PATH_METHOD[method](_driver(tmp_path), path)
    assert (tmp_path / _PARTIAL_KEY).read_bytes() == b"stale"


async def test_the_listing_never_shows_the_store_s_own_directory(tmp_path):
    driver = _driver(tmp_path)
    await driver.write_bytes("a.bin", b"a")
    (tmp_path / driver_module.PARTIAL_UPLOADS_DIRECTORY).mkdir(exist_ok=True)
    (tmp_path / _PARTIAL_KEY).write_bytes(b"stale")

    assert await driver.list_recursive() == ["a.bin"]
