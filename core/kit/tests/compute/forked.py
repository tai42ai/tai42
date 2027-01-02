"""Run a function in a forked child process and read back, within a bound, what it returned.

A child is made by a plain ``os.fork`` or as a daemonic ``multiprocessing`` child, reports its
function's JSON-encodable return value or the traceback it raised over a pipe, and exits through
``os._exit`` (a ``multiprocessing`` child through its own exit), so the test session's teardown
never runs in it.
"""

from __future__ import annotations

import multiprocessing
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from tai42_kit.compute.testing import read_report, report_to, wait_exit
from tai42_kit.process_testing import kill_process
from tai42_kit.time_testing import WAIT_TIMEOUT_S


@dataclass
class ForkedChild:
    """A forked child that runs one function and reports what it returned."""

    pid: int
    _report: int
    _reap: Callable[[float], int | None]

    def result(self, timeout: float = WAIT_TIMEOUT_S) -> Any:
        """What the child's function returned, as JSON; raises ``AssertionError`` with its traceback when it raised."""
        value = read_report(self._report, self.pid, timeout)
        exit_code = self._reap(timeout)
        assert exit_code == 0, f"the forked child {self.pid} exited with {exit_code}"
        return value


def fork_child(body: Callable[[], object]) -> ForkedChild:
    """Run ``body`` in a child made by a plain ``os.fork``."""
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the child, which exits through os._exit
        code = 1
        try:
            os.close(read_fd)
            code = report_to(write_fd, body)
        finally:
            os._exit(code)
    os.close(write_fd)
    return ForkedChild(pid, read_fd, lambda timeout: wait_exit(pid, timeout))


def fork_daemonic_child(body: Callable[[], object]) -> ForkedChild:
    """Run ``body`` in a daemonic ``multiprocessing`` child started by ``fork``."""
    read_fd, write_fd = os.pipe()

    def target() -> None:  # pragma: no cover - runs in the child
        os.close(read_fd)
        if report_to(write_fd, body) != 0:
            raise SystemExit(1)

    process = multiprocessing.get_context("fork").Process(target=target, daemon=True)
    process.start()
    os.close(write_fd)

    def reap(timeout: float) -> int | None:
        process.join(timeout)
        if process.exitcode is None:
            process.kill()
            process.join(timeout)
            raise AssertionError(f"the daemonic child {process.pid} did not exit within {timeout}s; it was killed")
        return process.exitcode

    assert process.pid is not None
    return ForkedChild(process.pid, read_fd, reap)


def in_forked_process(body: Callable[[], object], timeout: float = WAIT_TIMEOUT_S) -> Any:
    """Run ``body`` in a plain forked child and return what it returned."""
    return fork_child(body).result(timeout)


def report_and_exit(read_fd: int, pid: int, timeout: float = WAIT_TIMEOUT_S) -> tuple[object, int]:
    """The report on ``read_fd`` and the exit code of the child ``pid``, killed once its report fails."""
    try:
        report = read_report(read_fd, pid, timeout)
    except BaseException:
        kill_process(pid)
        wait_exit(pid, timeout)
        raise
    return report, wait_exit(pid, timeout)
