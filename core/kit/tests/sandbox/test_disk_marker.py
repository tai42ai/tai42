"""The disk marker's two commands, run by a real shell over two directories as the disks, and their reading."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from tai42_contract.sandbox import SESSION_MARKER_NAME, ExecResult, SandboxDiskLostError, SandboxError

from tai42_kit.capability_testing import argv_without_capabilities
from tai42_kit.sandbox.disk_marker import (
    check_markers_read,
    check_markers_written,
    disk_marker_paths,
    marker_read_command,
    marker_write_command,
)
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from .host_tools import host_tool

_KEY = "the-key"
_SESSION_ID = "sbx-1"

# The shells a session image may carry: the host's own ``sh``, and busybox's with its own ``head``.
_SHELLS = ("sh", "busybox")


@pytest.fixture(params=_SHELLS)
def shell(request: pytest.FixtureRequest) -> list[str]:
    if request.param == "busybox":
        return [host_tool("busybox"), "sh"]
    return ["sh"]


@pytest.fixture
def markers(tmp_path: Path) -> tuple[Path, Path]:
    """The two markers' paths, the workspace's and the home's, on disks that carry none; a blank in each path."""
    workspace, home = tmp_path / "the workspace", tmp_path / "the home"
    workspace.mkdir()
    home.mkdir()
    workspace_marker, home_marker = disk_marker_paths(workspace_path=str(workspace), home_path=str(home))
    return Path(workspace_marker), Path(home_marker)


async def _run(shell: list[str], command: list[str]) -> ExecResult:
    """Run ``command``, its ``sh`` the one ``shell`` names."""
    assert command[0] == "sh"
    proc = await asyncio.create_subprocess_exec(
        *shell, *command[1:], stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, stderr = await asyncio.wait_for(proc.communicate(), WAIT_TIMEOUT_S)
    assert proc.returncode is not None
    return ExecResult(exit_code=proc.returncode, stdout=stdout.decode(), stderr=stderr.decode())


async def _write(shell: list[str], markers: tuple[Path, Path]) -> None:
    result = await _run(shell, marker_write_command(_KEY, [str(path) for path in markers]))
    check_markers_written(result, session_id=_SESSION_ID)


async def _read(shell: list[str], markers: tuple[Path, Path]) -> None:
    result = await _run(shell, marker_read_command([str(path) for path in markers]))
    check_markers_read(result, session_id=_SESSION_ID, workspace_key=_KEY)


def _read_result(stdout: str) -> ExecResult:
    return ExecResult(exit_code=0, stdout=stdout, stderr="")


def test_the_markers_are_at_the_disks_roots_the_workspace_s_first() -> None:
    paths = disk_marker_paths(workspace_path="/workspace", home_path="/home/user")
    assert paths == (f"/workspace/{SESSION_MARKER_NAME}", f"/home/user/{SESSION_MARKER_NAME}")


async def test_the_write_leaves_the_key_as_each_marker_s_one_line_and_the_read_admits_it(
    shell: list[str], markers: tuple[Path, Path]
) -> None:
    await _write(shell, markers)
    assert [path.read_bytes() for path in markers] == [b"the-key\n", b"the-key\n"]
    await _read(shell, markers)


@pytest.mark.parametrize("content", [b"the-key", b"the-key\nmore\n"], ids=["no-trailing-newline", "a-second-line"])
async def test_the_read_takes_a_marker_s_first_line(
    shell: list[str], markers: tuple[Path, Path], content: bytes
) -> None:
    for path in markers:
        path.write_bytes(content)
    await _read(shell, markers)


@pytest.mark.parametrize(("lost", "disk"), [(0, "workspace"), (1, "home")], ids=["workspace", "home"])
@pytest.mark.parametrize(
    ("content", "marker_id", "found"),
    [
        pytest.param(None, None, "no marker", id="missing"),
        pytest.param(b"", None, "no marker", id="empty"),
        pytest.param(b"\nthe-key\n", None, "no marker", id="an-empty-first-line"),
        pytest.param(b"other\n", "other", "marker of other", id="foreign"),
        pytest.param(b"the-key \n", "the-key ", "marker of the-key ", id="the-key-and-a-blank"),
        pytest.param(b"a\x0cb\rc\n", "a\x0cb\rc", "marker of a\x0cb\rc", id="other-line-separators"),
    ],
)
async def test_a_disk_whose_marker_is_not_the_session_s_is_refused(
    shell: list[str],
    markers: tuple[Path, Path],
    lost: int,
    disk: str,
    content: bytes | None,
    marker_id: str | None,
    found: str,
) -> None:
    await _write(shell, markers)
    if content is None:
        markers[lost].unlink()
    else:
        markers[lost].write_bytes(content)
    with pytest.raises(SandboxDiskLostError) as refused:
        await _read(shell, markers)
    assert str(refused.value) == f"{disk} lost: {found}"
    assert (refused.value.disk, refused.value.marker_id) == (disk, marker_id)


async def test_the_workspace_is_refused_before_the_home(shell: list[str], markers: tuple[Path, Path]) -> None:
    markers[1].write_bytes(b"other\n")
    with pytest.raises(SandboxDiskLostError, match=r"^workspace lost: no marker$"):
        await _read(shell, markers)


@pytest.mark.parametrize("unreadable", [0, 1], ids=["workspace", "home"])
async def test_a_marker_that_is_there_and_cannot_be_read_fails_the_read(
    shell: list[str], markers: tuple[Path, Path], unreadable: int
) -> None:
    await _write(shell, markers)
    markers[unreadable].unlink()
    markers[unreadable].mkdir()
    with pytest.raises(
        SandboxError, match=r"^the disk marker read of sandbox session sbx-1 failed with exit code 1: head: "
    ) as failed:
        await _read(shell, markers)
    assert type(failed.value) is SandboxError


@pytest.mark.parametrize("closed", [0, 1], ids=["workspace", "home"])
async def test_a_marker_in_a_directory_that_cannot_be_searched_fails_the_read(
    shell: list[str], markers: tuple[Path, Path], closed: int
) -> None:
    await _write(shell, markers)
    disk = markers[closed].parent
    disk.chmod(0)
    try:
        with pytest.raises(SandboxError) as failed:
            await _read(argv_without_capabilities(shell), markers)
    finally:
        disk.chmod(0o700)
    assert type(failed.value) is SandboxError
    assert str(failed.value) == (
        f"the disk marker read of sandbox session sbx-1 failed with exit code 1: {disk}: cannot be searched"
    )


@pytest.mark.parametrize("unwritable", [0, 1], ids=["workspace", "home"])
async def test_a_marker_that_cannot_be_written_fails_the_write(
    shell: list[str], markers: tuple[Path, Path], unwritable: int
) -> None:
    markers[unwritable].mkdir()
    with pytest.raises(
        SandboxError, match=r"^the disk marker write of sandbox session sbx-1 failed with exit code \d+: tai-marker: "
    ) as failed:
        await _write(shell, markers)
    assert type(failed.value) is SandboxError


@pytest.mark.parametrize(
    "stdout",
    ["", "the-key\n", "the-key\nthe-key", "the-key\nthe-key\nthe-key\n", "the-key\nthe-key\nthe-key"],
    ids=["nothing", "one-line", "a-cut-line", "three-lines", "a-cut-third-line"],
)
def test_an_output_that_is_not_one_line_per_disk_is_a_failure(stdout: str) -> None:
    with pytest.raises(
        SandboxError,
        match=r"^the disk marker read of sandbox session sbx-1 did not print one line for each of its 2 disks$",
    ) as failed:
        check_markers_read(_read_result(stdout), session_id=_SESSION_ID, workspace_key=_KEY)
    assert type(failed.value) is SandboxError


async def test_each_command_takes_the_paths_it_is_given(shell: list[str], markers: tuple[Path, Path]) -> None:
    only = [str(markers[0])]
    written = await _run(shell, marker_write_command(_KEY, only))
    assert (written.exit_code, written.stdout) == (0, "")
    assert not markers[1].exists()
    read = await _run(shell, marker_read_command(only))
    assert (read.exit_code, read.stdout) == (0, "the-key\n")
