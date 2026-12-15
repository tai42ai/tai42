"""The replacement of a file: its content and mode, what a failure leaves, the order things reach the disk."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import NoReturn

import pytest

from tai42_agents.claude_code.engine.file_replacement import discard_sibling, replace_file


@pytest.fixture
def path(tmp_path: Path) -> Path:
    path = tmp_path / "file"
    path.write_bytes(b"earlier")
    return path


def _replace(path: Path, *, mode: int = 0o600) -> None:
    replace_file(path, b"new\r\n\xff", sibling_suffix=".new", mode=mode)


# Read-only, and wider than what a common umask lets a new file have.
@pytest.mark.parametrize("mode", [0o400, 0o666])
def test_the_file_takes_the_content_and_the_mode_and_no_sibling_stays(path: Path, mode: int) -> None:
    _replace(path, mode=mode)
    assert path.read_bytes() == b"new\r\n\xff"
    assert stat.S_IMODE(path.stat().st_mode) == mode
    assert list(path.parent.iterdir()) == [path]


def test_a_file_that_is_not_there_is_made(tmp_path: Path) -> None:
    _replace(tmp_path / "file")
    assert (tmp_path / "file").read_bytes() == b"new\r\n\xff"


def test_a_sibling_a_killed_write_left_is_discarded(path: Path) -> None:
    leftover = path.with_name("file.new")
    leftover.write_bytes(b"a longer content, torn in the mid")
    leftover.chmod(0o400)
    _replace(path)
    assert path.read_bytes() == b"new\r\n\xff"
    assert list(path.parent.iterdir()) == [path]


def test_a_sibling_that_cannot_be_removed_raises_and_stays(path: Path) -> None:
    sibling = path.with_name("file.new")
    sibling.mkdir()
    with pytest.raises(IsADirectoryError):
        discard_sibling(path, sibling_suffix=".new")
    assert sibling.is_dir()


def test_a_directory_that_is_not_there_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        _replace(tmp_path / "absent" / "file")


def test_a_failure_before_the_rename_leaves_the_file_as_it_was(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def full_disk(descriptor: int) -> NoReturn:
        raise OSError("no space left")

    monkeypatch.setattr(os, "fsync", full_disk)
    with pytest.raises(OSError, match=r"^no space left$"):
        _replace(path)
    assert path.read_bytes() == b"earlier"


def test_a_directory_that_cannot_be_synced_raises_with_the_new_file_in_place(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse_the_directory(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError("the directory was not synced")

    monkeypatch.setattr(os, "fsync", refuse_the_directory)
    with pytest.raises(OSError, match=r"^the directory was not synced$"):
        _replace(path)
    assert path.read_bytes() == b"new\r\n\xff"


def test_the_content_reaches_the_disk_before_it_takes_the_name(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    synced: list[tuple[int, int, bytes]] = []

    def record(descriptor: int) -> None:
        status = os.fstat(descriptor)
        synced.append((status.st_ino, stat.S_IMODE(status.st_mode), path.read_bytes()))

    monkeypatch.setattr(os, "fsync", record)
    _replace(path, mode=0o640)

    directory = path.parent.stat()
    assert synced == [
        (path.stat().st_ino, 0o640, b"earlier"),
        (directory.st_ino, stat.S_IMODE(directory.st_mode), b"new\r\n\xff"),
    ]
