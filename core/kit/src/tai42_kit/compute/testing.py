"""Forked processes that report what a function returned, and a compute pool of one worker, for tests.

A forked process runs its function and reports the JSON-encodable value it returned, or the
traceback it raised, over a pipe. The report carries its own length, so it is read as soon as it
is whole, while processes the reporter forked still hold the pipe's write end. A process that does
not report or exit within its bound is killed and the wait fails, so a hang fails the test instead
of holding the session.
"""

from __future__ import annotations

import json
import os
import select
import struct
import time
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from tai42_kit.compute.process_pool import stop_compute_pool
from tai42_kit.process_testing import kill_process

__all__ = [
    "REPORT_BOUND_SECONDS",
    "one_compute_worker",
    "read_report",
    "report_to",
    "wait_exit",
]

REPORT_BOUND_SECONDS = 30.0
_LENGTH = struct.Struct(">Q")
_WORKERS_VARIABLE = "COMPUTE_WORKERS"
_EXIT_POLL_SECONDS = 0.01


def report_to(write_fd: int, body: Callable[[], object]) -> int:
    """Run ``body`` and write what it returned, or its traceback, to ``write_fd``; return the exit code to use."""
    try:
        outcome: dict[str, object] = {"value": body()}
        code = 0
    except BaseException:  # every failure of the body is the process's report
        outcome = {"error": traceback.format_exc()}
        code = 1
    encoded = json.dumps(outcome).encode()
    view = memoryview(_LENGTH.pack(len(encoded)) + encoded)
    while view:
        view = view[os.write(write_fd, view) :]
    os.close(write_fd)
    return code


def read_report(read_fd: int, pid: int, timeout: float = REPORT_BOUND_SECONDS) -> object:
    """The value reported on ``read_fd`` by ``pid``; ``pid`` is killed and the read fails when none comes in time."""
    report = _read_within(read_fd, pid, timeout)
    if report is None:
        raise AssertionError(f"no report from the forked process {pid}")
    outcome = json.loads(report)
    if "error" in outcome:
        raise AssertionError(f"the forked process {pid} failed:\n{outcome['error']}")
    return outcome["value"]


def _read_within(read_fd: int, pid: int, timeout: float) -> bytes | None:
    """The report's bytes once whole; ``None`` when the write end closed before it was."""
    deadline = time.monotonic() + timeout
    data = bytearray()
    try:
        while len(data) < _LENGTH.size or len(data) < _LENGTH.size + _LENGTH.unpack_from(data)[0]:
            ready, _, _ = select.select([read_fd], [], [], max(deadline - time.monotonic(), 0))
            if not ready:
                kill_process(pid)
                raise AssertionError(f"the forked process {pid} did not report within {timeout}s; it was killed")
            chunk = os.read(read_fd, 65536)
            if not chunk:
                return None
            data += chunk
        return bytes(data[_LENGTH.size :])
    finally:
        os.close(read_fd)


def wait_exit(pid: int, timeout: float = REPORT_BOUND_SECONDS) -> int:
    """Reap the forked ``pid``; its exit code (negative: the signal that ended it). Killed past ``timeout``."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            return os.waitstatus_to_exitcode(status)
        time.sleep(_EXIT_POLL_SECONDS)
    kill_process(pid)
    os.waitpid(pid, 0)
    raise AssertionError(f"the forked process {pid} did not exit within {timeout}s; it was killed")


@contextmanager
def one_compute_worker() -> Iterator[None]:
    """Size the compute pool to one worker for the block, with no pool running when it starts or once it ends.

    A process forked inside the block inherits no running pool. The sizing before it is restored
    on exit.
    """
    kept = os.environ.get(_WORKERS_VARIABLE)
    os.environ[_WORKERS_VARIABLE] = "1"
    stop_compute_pool()
    try:
        yield
    finally:
        stop_compute_pool()
        if kept is None:
            del os.environ[_WORKERS_VARIABLE]
        else:
            os.environ[_WORKERS_VARIABLE] = kept
