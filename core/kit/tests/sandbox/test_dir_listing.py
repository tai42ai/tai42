"""A directory listed by the kit's command under real ``find`` and ``stat``, and the results it refuses to read."""

from __future__ import annotations

import os
import stat
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from tai42_contract.sandbox import ExecResult, SandboxDirEntry, SandboxError

from tai42_kit.sandbox.dir_listing import dir_entry_kind, list_dir_command, listed_entries
from tai42_kit.time_testing import WAIT_TIMEOUT_S


def _list(directory: Path, image_path: str) -> list[SandboxDirEntry]:
    done = subprocess.run(
        list_dir_command(str(directory)),
        env={"PATH": image_path},
        capture_output=True,
        text=True,
        timeout=WAIT_TIMEOUT_S,
    )
    result = ExecResult(exit_code=done.returncode, stdout=done.stdout, stderr=done.stderr)
    return listed_entries(result, path=str(directory))


def test_every_entry_is_listed_with_its_kind_its_bytes_and_its_time(tmp_path: Path, image_path: str) -> None:
    (tmp_path / "file").write_bytes(b"abc")
    (tmp_path / "empty").write_bytes(b"")
    (tmp_path / ".hidden").write_bytes(b"h")
    (tmp_path / "dir").mkdir()
    (tmp_path / "dir" / "inside").write_bytes(b"not listed")
    (tmp_path / "to-dir").symlink_to("dir")
    (tmp_path / "dangling").symlink_to("gone")
    os.mkfifo(tmp_path / "fifo")
    os.utime(tmp_path / "file", (1_700_000_000, 1_700_000_000))
    entries = {entry.name: entry for entry in _list(tmp_path, image_path)}
    assert {name: entry.kind for name, entry in entries.items()} == {
        "file": "file",
        "empty": "file",
        ".hidden": "file",
        "dir": "dir",
        "to-dir": "file",
        "dangling": "file",
        "fifo": "file",
    }
    assert (entries["file"].bytes, entries["empty"].bytes) == (3, 0)
    assert entries["file"].modified_at == datetime.fromtimestamp(1_700_000_000, UTC)


def test_a_name_holding_the_record_s_own_marks_is_one_entry(tmp_path: Path, image_path: str) -> None:
    names = {"a|b", "a\nb", "a|81a4|3|5\nb", "\nlead", "trail\n", " ", "-n"}
    for name in names:
        (tmp_path / name).write_bytes(b"x")
    entries = _list(tmp_path, image_path)
    assert {entry.name for entry in entries} == names
    assert {(entry.kind, entry.bytes) for entry in entries} == {("file", 1)}


def test_an_empty_directory_lists_nothing(tmp_path: Path, image_path: str) -> None:
    assert _list(tmp_path, image_path) == []


def test_a_listing_that_failed_raises_with_the_command_s_error(tmp_path: Path, image_path: str) -> None:
    with pytest.raises(SandboxError, match=r"^the listing of '.*gone' failed \(exit 1\): find: .*No such file"):
        _list(tmp_path / "gone", image_path)


def test_a_listing_cut_at_the_output_bound_raises() -> None:
    cut = ExecResult(exit_code=137, stdout="/ws/a|81a4|1|5\n", stderr="", output_truncated=True, output_bytes_dropped=9)
    with pytest.raises(SandboxError, match=r"^the listing of '/ws' passes the exec output bound$"):
        listed_entries(cut, path="/ws")


@pytest.mark.parametrize(
    "stdout",
    [
        pytest.param("noise\n/ws/a|81a4|1|5\n", id="output-before-the-records"),
        pytest.param("/ws/a|81a4|1\n", id="a-missing-field"),
        pytest.param("/ws/a|file|1|5\n", id="a-mode-that-is-no-number"),
        pytest.param("/ws/a|81a4|-1|5\n", id="a-negative-size"),
        pytest.param("/ws/a|81a4|1|999999999999999999999\n", id="a-time-past-any-date"),
    ],
)
def test_output_that_is_not_the_command_s_raises(stdout: str) -> None:
    with pytest.raises(SandboxError, match=r"^the listing of '/ws' (is not its command's output|holds a record)"):
        listed_entries(ExecResult(exit_code=0, stdout=stdout, stderr=""), path="/ws")


@pytest.mark.parametrize(
    ("mode", "kind"),
    [(stat.S_IFDIR, "dir"), (stat.S_IFREG, "file"), (stat.S_IFLNK, "file"), (stat.S_IFBLK, "file")],
)
def test_a_directory_alone_is_listed_as_dir(mode: int, kind: str) -> None:
    assert dir_entry_kind(mode | 0o755) == kind
