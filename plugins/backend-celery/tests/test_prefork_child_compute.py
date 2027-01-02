"""A prefork child of a fork-guarded worker runs its compute jobs in the worker's compute pool.

celery's prefork pool forks its children as daemonic billiard processes, which the standard library
refuses children of their own, so a child cannot start compute workers: its jq evaluation runs in
the pool of the worker that forked it. The worker's part is played by a forked helper process, so
the test session's own process never installs the guard or shares its pool.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator

import pytest
from billiard.context import ForkProcess
from billiard.process import current_process
from tai42_kit.backend import fork_safety
from tai42_kit.compute import share_compute_pool, stop_compute_pool
from tai42_kit.compute.testing import (
    one_compute_worker,
    read_report,
    report_to,
    wait_exit,
)
from tai42_kit.fork_gate import ForkGate
from tai42_kit.process_testing import kill_process
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tai42_kit.utils.data.jq_library import NO_LIBRARY
from tai42_kit.utils.data.jq_library_provider import pinned
from tai42_kit.utils.data.jq_util import run_jq_first

pytestmark = pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")


@pytest.fixture(autouse=True)
def _one_worker() -> Iterator[None]:
    """The helper process inherits no running pool, and starts one of a single worker."""
    with one_compute_worker():
        yield


def test_a_daemonic_billiard_child_of_a_fork_guarded_process_evaluates_jq(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fork_safety, "share_compute_pool", share_compute_pool)
    read_fd, write_fd = os.pipe()
    helper = os.fork()
    if helper == 0:  # pragma: no cover - the fork-guarded process, which exits through os._exit
        code = 1
        try:
            os.close(read_fd)
            code = report_to(write_fd, _fork_guarded_process)
        finally:
            os._exit(code)
    os.close(write_fd)

    assert read_report(read_fd, helper) == {"daemon": True, "exit_code": 0, "value": [2, 4, 6]}
    assert wait_exit(helper) == 0


def _fork_guarded_process() -> object:  # pragma: no cover - runs in the forked helper process
    """Guard this process's forks, then evaluate jq in a daemonic billiard child; what the child saw."""
    fork_safety.guard_forks(ForkGate(), timeout=5.0)
    try:
        read_fd, write_fd = os.pipe()

        def child() -> None:
            os.close(read_fd)
            if report_to(write_fd, _evaluates_jq) != 0:
                raise SystemExit(1)

        process = ForkProcess(target=child, daemon=True)
        process.start()
        os.close(write_fd)
        assert process.pid is not None
        seen = read_report(read_fd, process.pid)
        process.join(WAIT_TIMEOUT_S)
        if process.exitcode is None:
            kill_process(process.pid)
            process.join(WAIT_TIMEOUT_S)
            raise AssertionError(
                f"the billiard child {process.pid} did not exit within {WAIT_TIMEOUT_S}s; it was killed"
            )
        assert isinstance(seen, dict)
        return {**seen, "exit_code": process.exitcode}
    finally:
        stop_compute_pool()


def _evaluates_jq() -> object:  # pragma: no cover - runs in the billiard child
    with pinned(NO_LIBRARY):
        value = asyncio.run(run_jq_first("[.[] * 2]", [1, 2, 3]))
    return {"daemon": current_process().daemon, "value": value}
