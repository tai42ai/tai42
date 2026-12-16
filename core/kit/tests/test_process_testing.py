"""The host-process test helpers: a kill ends a process or its group and a gone one is no error, a process is gone
once reaped and not while it runs, a process's stat fields are read past its command name and are none once it
is reaped, even between the open and the read, a process has ended once it exits and not while it runs, a
flock's and a POSIX record lock's holder and waiter are named, a lock line names its file by device and inode, a
file is named by its mount's device and its inode, and the loop serves while a child computes and not while a
job holds it."""

from __future__ import annotations

import asyncio
import fcntl
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tai42_kit import time_testing
from tai42_kit.process_testing import (
    _file_identity,
    _pids_locking,
    flock_pids,
    kill_process,
    kill_process_group,
    loop_serves_while_a_descendant_computes,
    posix_lock_pids,
    process_has_ended,
    process_is_gone,
    process_stat_fields,
    until_a_descendant_computes,
)
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until_blocking

pytestmark = pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")


@pytest.fixture
def fork_sleeper() -> Iterator[Callable[..., int]]:
    """Fork sleeping children; each one the test left unreaped is killed and reaped when it ends, passed or failed."""
    pids: list[int] = []

    def fork(*, own_group: bool = False) -> int:
        pid = os.fork()
        if pid == 0:  # pragma: no cover - runs in the child
            if own_group:
                os.setpgid(0, 0)
            time.sleep(60)
            os._exit(0)
        pids.append(pid)
        if own_group:
            os.setpgid(pid, pid)
        return pid

    yield fork
    for pid in pids:
        try:
            reaped, _ = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:  # the test reaped it, so its number may be another process's now
            continue
        if reaped == 0:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)


def _reaped_exit_code(pid: int) -> int:
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status)


def test_kill_process_ends_the_process_and_a_reaped_one_is_no_error(fork_sleeper: Callable[..., int]) -> None:
    pid = fork_sleeper()
    kill_process(pid)
    assert _reaped_exit_code(pid) == -signal.SIGKILL
    kill_process(pid)


def test_kill_process_group_ends_the_group_and_a_gone_one_is_no_error(fork_sleeper: Callable[..., int]) -> None:
    pid = fork_sleeper(own_group=True)
    kill_process_group(pid)
    assert _reaped_exit_code(pid) == -signal.SIGKILL
    kill_process_group(pid)


async def test_a_process_that_exited_and_was_reaped_is_gone() -> None:
    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the child
        os._exit(0)
    assert _reaped_exit_code(pid) == 0
    assert await process_is_gone(pid) is True


async def test_a_running_process_is_not_gone_within_the_bound(
    monkeypatch: pytest.MonkeyPatch, fork_sleeper: Callable[..., int]
) -> None:
    monkeypatch.setattr(time_testing, "WAIT_TIMEOUT_S", 0.2)
    pid = fork_sleeper()
    assert await process_is_gone(pid) is False


def test_the_stat_fields_are_read_past_a_command_name_holding_a_parenthesis(tmp_path: Path) -> None:
    program = tmp_path / "a) S 1"
    program.symlink_to(Path(sys.executable))
    named = subprocess.Popen([program, "-c", "import time; time.sleep(60)"])
    try:
        assert Path(f"/proc/{named.pid}/comm").read_text() == f"{program.name}\n"
        assert int(process_stat_fields(named.pid)[1]) == os.getpid()
    finally:
        named.kill()
        named.wait(WAIT_TIMEOUT_S)


def test_a_reaped_process_has_no_stat_fields_and_has_ended(fork_sleeper: Callable[..., int]) -> None:
    pid = fork_sleeper()
    kill_process(pid)
    _reaped_exit_code(pid)
    assert process_stat_fields(pid) == []
    assert process_has_ended(pid) is True


@pytest.mark.parametrize(("read", "outcome"), [(process_stat_fields, []), (process_has_ended, True)])
def test_a_process_reaped_between_the_stat_open_and_its_read_has_no_stat_fields_and_has_ended(
    monkeypatch: pytest.MonkeyPatch, read: Callable[[int], Any], outcome: object, fork_sleeper: Callable[..., int]
) -> None:
    pid = fork_sleeper()
    stat_path = Path(f"/proc/{pid}/stat")
    read_text = Path.read_text

    def read_once_reaped(path: Path, *args: Any, **kwargs: Any) -> str:
        if path != stat_path:
            return read_text(path, *args, **kwargs)
        with path.open() as stat:
            kill_process(pid)
            _reaped_exit_code(pid)
            return stat.read()

    monkeypatch.setattr(Path, "read_text", read_once_reaped)
    assert read(pid) == outcome


def test_a_running_process_has_not_ended_and_an_exited_one_has_before_its_reap(
    fork_sleeper: Callable[..., int],
) -> None:
    pid = fork_sleeper()
    assert process_has_ended(pid) is False
    kill_process(pid)
    os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)  # exited, left unreaped
    assert process_stat_fields(pid)[0] == "Z"
    assert process_has_ended(pid) is True
    _reaped_exit_code(pid)


def test_flock_pids_names_the_holder_and_a_process_waiting_for_the_lock(tmp_path: Path) -> None:
    path = tmp_path / "lock"
    path.touch()
    held = os.open(path, os.O_RDONLY)
    fcntl.flock(held, fcntl.LOCK_EX)
    take = "import fcntl, os, sys; fcntl.flock(os.open(sys.argv[1], os.O_RDONLY), fcntl.LOCK_EX)"
    waiter = subprocess.Popen([sys.executable, "-c", take, str(path)])
    try:
        poll_until_blocking(lambda: waiter.pid in flock_pids(path)[1])
        assert flock_pids(path) == (frozenset({os.getpid()}), frozenset({waiter.pid}))
    finally:
        os.close(held)
        waiter.wait(WAIT_TIMEOUT_S)
    assert flock_pids(path) == (frozenset(), frozenset())


def test_a_lock_line_names_its_file_by_device_and_inode() -> None:
    lines = [
        "2: FLOCK  ADVISORY  WRITE 2001 08:01:7864554 0 EOF",
        "3: FLOCK  ADVISORY  WRITE 1568 00:2f:7864554 0 EOF",
        "4: -> FLOCK  ADVISORY  WRITE 1569 08:01:7864554 0 EOF",
        "5: POSIX  ADVISORY  WRITE 699 08:01:7864554 0 EOF",
    ]
    assert _pids_locking(lines, "FLOCK", "08:01:7864554") == (frozenset({2001}), frozenset({1569}))
    assert _pids_locking(lines, "POSIX", "08:01:7864554") == (frozenset({699}), frozenset())


def test_a_file_is_named_by_its_mount_device_and_inode() -> None:
    fdinfo = ["pos:\t0", "flags:\t02", "mnt_id:\t29", "ino:\t7864554"]
    mountinfo = [
        "29 1 0:45 /@ / rw,relatime - btrfs /dev/sda2 rw",
        "30 1 8:1 / /boot rw - ext4 /dev/sda1 rw",
    ]
    assert _file_identity(fdinfo, mountinfo) == "00:2d:7864554"
    with pytest.raises(LookupError):
        _file_identity(fdinfo, mountinfo[1:])


def test_posix_lock_pids_names_the_holder_and_a_process_waiting_for_the_lock(tmp_path: Path) -> None:
    path = tmp_path / "lock"
    path.touch()
    held = os.open(path, os.O_RDWR)
    fcntl.lockf(held, fcntl.LOCK_EX)
    take = "import fcntl, os, sys; fcntl.lockf(os.open(sys.argv[1], os.O_RDWR), fcntl.LOCK_EX)"
    waiter = subprocess.Popen([sys.executable, "-c", take, str(path)])
    try:
        poll_until_blocking(lambda: waiter.pid in posix_lock_pids(path)[1])
        assert posix_lock_pids(path) == (frozenset({os.getpid()}), frozenset({waiter.pid}))
    finally:
        os.close(held)
        waiter.wait(WAIT_TIMEOUT_S)
    assert posix_lock_pids(path) == (frozenset(), frozenset())


async def test_the_loop_serves_while_a_child_computes() -> None:
    child = await asyncio.create_subprocess_exec(sys.executable, "-c", "while True: pass")
    job = asyncio.ensure_future(asyncio.wait_for(child.wait(), WAIT_TIMEOUT_S))
    try:
        await until_a_descendant_computes(job)
        assert not job.done()
        assert await loop_serves_while_a_descendant_computes(job)
    finally:
        child.kill()
        await job


async def test_a_job_that_holds_the_loop_leaves_it_no_pass() -> None:
    async def holding() -> int:
        return sum(range(1_000_000))

    job = asyncio.ensure_future(holding())
    assert not await loop_serves_while_a_descendant_computes(job)
    assert job.done()
