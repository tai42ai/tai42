"""The forked-process test helpers: a forked process's report is read back as its value or its
traceback, its exit is reaped, a silent process fails the read and is killed, and the pool is
sized to one worker for a block alone and stopped at its end."""

from __future__ import annotations

import asyncio
import operator
import os
import signal
import time
from collections.abc import Callable

import pytest

from tai42_kit.compute import compute_pool
from tai42_kit.compute.testing import (
    one_compute_worker,
    read_report,
    report_to,
    wait_exit,
)

pytestmark = pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")


def _raise() -> object:
    raise ValueError("body failed")


def _forked(body: Callable[[], object]) -> tuple[int, int]:
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the child
        os.close(read_fd)
        os._exit(report_to(write_fd, body))
    os.close(write_fd)
    return pid, read_fd


def test_a_reported_value_is_read_back_and_the_exit_reaped() -> None:
    pid, read_fd = _forked(lambda: {"pid": "child"})
    assert read_report(read_fd, pid) == {"pid": "child"}
    assert wait_exit(pid) == 0


def test_a_raised_body_is_read_back_as_its_traceback() -> None:
    pid, read_fd = _forked(_raise)
    with pytest.raises(AssertionError, match="body failed"):
        read_report(read_fd, pid)
    assert wait_exit(pid) == 1


def test_a_process_that_does_not_report_in_time_is_killed() -> None:
    pid, read_fd = _forked(lambda: time.sleep(60))
    with pytest.raises(AssertionError, match="did not report within"):
        read_report(read_fd, pid, timeout=0.2)
    assert wait_exit(pid) == -signal.SIGKILL


def test_one_compute_worker_sizes_the_pool_for_the_block_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COMPUTE_WORKERS", "4")
    with one_compute_worker():
        assert os.environ["COMPUTE_WORKERS"] == "1"
    assert os.environ["COMPUTE_WORKERS"] == "4"


def test_one_compute_worker_stops_the_pool_the_block_started() -> None:
    with one_compute_worker():
        started = compute_pool()
        assert asyncio.run(started.run(operator.add, 1, 1)) == 2
    with pytest.raises(RuntimeError, match="was stopped"):
        asyncio.run(started.run(operator.add, 1, 1))
