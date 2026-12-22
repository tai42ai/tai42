"""Whether a host process or process group exists: a process exists until it is reaped, a group until its last
process is gone, one another user owns exists, and none has a number below one."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from tai42_kit.process_existence import process_exists, process_group_exists
from tai42_kit.time_testing import WAIT_TIMEOUT_S


@contextmanager
def _sleeper(*, own_group: bool = False) -> Iterator[subprocess.Popen[bytes]]:
    """A sleeping child, killed and reaped on exit whatever the test's verdict."""
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=own_group)
    try:
        yield process
    finally:
        process.kill()
        process.wait(WAIT_TIMEOUT_S)


def _kill_and_leave_unreaped(process: subprocess.Popen[bytes]) -> None:
    process.kill()
    os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)


def test_a_process_exists_until_it_is_reaped() -> None:
    with _sleeper() as process:
        assert process_exists(process.pid) is True
        _kill_and_leave_unreaped(process)
        assert process_exists(process.pid) is True
        process.wait(WAIT_TIMEOUT_S)
        assert process_exists(process.pid) is False


def test_a_process_group_exists_until_its_last_process_is_reaped() -> None:
    with _sleeper(own_group=True) as process:
        assert process_group_exists(process.pid) is True
        _kill_and_leave_unreaped(process)
        assert process_group_exists(process.pid) is True
        process.wait(WAIT_TIMEOUT_S)
        assert process_group_exists(process.pid) is False


def test_a_process_and_a_group_another_user_owns_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(pid: int, sig: int) -> None:
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

    monkeypatch.setattr(os, "kill", refuse)
    monkeypatch.setattr(os, "killpg", refuse)
    assert process_exists(1) is True
    assert process_group_exists(1) is True


@pytest.mark.parametrize("number", [0, -1, -os.getpgrp()])
def test_no_process_and_no_group_has_a_number_below_one(number: int) -> None:
    assert process_exists(number) is False
    assert process_group_exists(number) is False
