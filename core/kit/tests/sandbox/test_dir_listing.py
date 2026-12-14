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


def _run(command: list[str], image_path: str) -> ExecResult:
    done = subprocess.run(
        command, env={"PATH": image_path}, capture_output=True, text=True, timeout=WAIT_TIMEOUT_S, check=False
    )
    return ExecResult(exit_code=done.returncode, stdout=done.stdout, stderr=done.stderr)


def _list(directory: Path, image_path: str) -> list[SandboxDirEntry]:
    return listed_entries(_run(list_dir_command(str(directory)), image_path), path=str(directory))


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


@pytest.mark.parametrize("name", ["gone", "it's gone"])
def test_an_entry_gone_before_its_stat_is_left_out(tmp_path: Path, image_path: str, name: str) -> None:
    (tmp_path / "kept").write_bytes(b"abc")
    find = list_dir_command(str(tmp_path))
    # The stat the listing runs, given an entry that went after the directory was read.
    stat_both = [*find[: find.index("find")], *find[find.index("stat") : find.index("{}")]]
    result = _run([*stat_both, str(tmp_path / name), str(tmp_path / "kept")], image_path)
    assert result.exit_code == 1
    assert [(entry.name, entry.bytes) for entry in listed_entries(result, path=str(tmp_path))] == [("kept", 3)]


def test_an_entry_gone_before_find_reads_it_is_left_out(tmp_path: Path, image_path: str) -> None:
    # What find says of an entry that went is what it says of any path with nothing at it.
    result = _run(list_dir_command(str(tmp_path / "gone")), image_path)
    assert result.exit_code == 1
    assert listed_entries(result, path=str(tmp_path)) == []


@pytest.mark.parametrize(
    ("exit_code", "stderr"),
    [
        pytest.param(1, "", id="no-error-said"),
        pytest.param(1, "stat: cannot statx '/ws/a': Permission denied\n", id="an-entry-that-cannot-be-read"),
        pytest.param(
            1,
            "stat: cannot statx '/ws/a': No such file or directory\nstat: cannot statx '/ws/b': Permission denied\n",
            id="an-entry-gone-and-one-that-cannot-be-read",
        ),
        pytest.param(1, "find: 'stat': No such file or directory\n", id="no-stat-in-the-image"),
        pytest.param(1, "find: '/ws': No such file or directory\n", id="the-directory-itself-gone"),
        pytest.param(137, "stat: cannot statx '/ws/a': No such file or directory\n", id="a-command-killed"),
    ],
)
def test_any_other_failure_of_the_command_raises(exit_code: int, stderr: str) -> None:
    failed = ExecResult(exit_code=exit_code, stdout="/ws/kept|81a4|1|5\n", stderr=stderr)
    with pytest.raises(SandboxError, match=rf"^the listing of '/ws' failed \(exit {exit_code}\): "):
        listed_entries(failed, path="/ws")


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
