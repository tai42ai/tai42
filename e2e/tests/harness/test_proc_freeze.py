"""Harness self-test: a frozen process stands stopped, alive, until it is thawed, and its whole group with it."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from tai42_kit.process_stat import process_stat_fields

from tai42_e2e import procs
from tai42_e2e.waiting import wait_for

pytestmark = pytest.mark.needs("no-stack")


def _state(pid: int) -> str:
    """The kernel's one-letter state of ``pid``: ``T`` stopped, ``S`` sleeping."""
    return process_stat_fields(pid)[0]


def test_a_frozen_process_stays_alive_and_stopped_until_it_is_thawed(tmp_path: Path) -> None:
    handle = procs.ProcessHandle(
        name="frozen",
        argv=[sys.executable, "-c", "import time; time.sleep(60)"],
        cwd=tmp_path,
        env={},
        log_path=tmp_path / "frozen.log",
    )
    handle.start()
    try:
        handle.freeze()
        wait_for(lambda: _state(handle.pid) == "T" or None, deadline=10.0, message="the process was never stopped")
        assert handle.is_running()
        handle.thaw()
        wait_for(lambda: _state(handle.pid) != "T" or None, deadline=10.0, message="the process was never let go on")
        assert handle.is_running()
    finally:
        handle.kill_now()


def test_the_state_of_a_process_that_is_gone_is_refused() -> None:
    process = subprocess.Popen(["true"])
    process.wait()

    with pytest.raises(IndexError):
        _state(process.pid)


def test_freezing_a_process_that_is_not_running_is_refused(tmp_path: Path) -> None:
    handle = procs.ProcessHandle(name="unstarted", argv=[], cwd=tmp_path, env={}, log_path=tmp_path / "unused.log")
    with pytest.raises(RuntimeError, match="is not running; there is nothing to freeze"):
        handle.freeze()
