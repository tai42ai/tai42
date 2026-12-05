"""The host-process test helpers: a kill ends a process or its group and a gone one is no error, a
group is alive until its last process is killed, and a process is gone once reaped and not while it
runs."""

from __future__ import annotations

import os
import signal
import time

import pytest

from tai42_kit import process_testing
from tai42_kit.process_testing import kill_process, kill_process_group, process_group_alive, process_is_gone

pytestmark = pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")


def _fork_sleeper(*, own_group: bool = False) -> int:
    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the child
        if own_group:
            os.setpgid(0, 0)
        time.sleep(60)
        os._exit(0)
    if own_group:
        os.setpgid(pid, pid)
    return pid


def _reaped_exit_code(pid: int) -> int:
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status)


def test_kill_process_ends_the_process_and_a_reaped_one_is_no_error() -> None:
    pid = _fork_sleeper()
    kill_process(pid)
    assert _reaped_exit_code(pid) == -signal.SIGKILL
    kill_process(pid)


def test_kill_process_group_ends_the_group_and_a_gone_one_is_no_error() -> None:
    pid = _fork_sleeper(own_group=True)
    kill_process_group(pid)
    assert _reaped_exit_code(pid) == -signal.SIGKILL
    kill_process_group(pid)


def test_a_process_group_is_alive_until_its_last_process_is_killed() -> None:
    pid = _fork_sleeper(own_group=True)
    assert process_group_alive(pid) is True
    kill_process(pid)
    os.waitpid(pid, 0)
    kill_process(pid)
    assert process_group_alive(pid) is False


async def test_a_process_that_exited_and_was_reaped_is_gone() -> None:
    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the child
        os._exit(0)
    assert _reaped_exit_code(pid) == 0
    assert await process_is_gone(pid) is True


async def test_a_running_process_is_not_gone_within_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_testing, "_PROCESS_GONE_TIMEOUT_SECONDS", 0.2)
    pid = _fork_sleeper()
    try:
        assert await process_is_gone(pid) is False
    finally:
        kill_process(pid)
        os.waitpid(pid, 0)
