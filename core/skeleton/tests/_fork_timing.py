"""Time a process fork while the process's forks are guarded."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator

import pytest
from tai42_kit.fork_gate import fork_gate
from tai42_kit.time_testing import WAIT_TIMEOUT_S

# Past every wait a test makes and under the per-test timeout: a guarded fork that waited on its own
# reload or rebuild fails the test's ``WAIT_TIMEOUT_S`` bound.
_GUARD_WAIT = 1.5 * WAIT_TIMEOUT_S


@pytest.fixture
def forks_guarded() -> Iterator[None]:
    """Guard the process's forks for one test; the guard held before it is back after it."""
    with fork_gate.without_fork_guard():
        fork_gate.guard_forks(timeout=_GUARD_WAIT)
        yield


def fork_and_time() -> float:
    """Fork a child that exits at once, wait for it and return the seconds the fork and wait took."""
    started = time.monotonic()
    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the child
        os._exit(0)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    return time.monotonic() - started
