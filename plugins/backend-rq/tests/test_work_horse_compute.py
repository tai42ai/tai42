"""A work horse of a fork-guarded worker runs its compute jobs in the worker's compute pool.

rq forks one work horse per job; the horse runs the job and ends. Its jq evaluation runs in the
pool of the worker that forked it, so the horse starts no compute workers of its own. The worker's
part is played by a forked helper process, so the test session's own process never installs the
guard or shares its pool.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from types import SimpleNamespace

import fakeredis
import pytest
from rq import Queue
from tai42_kit.backend import fork_safety
from tai42_kit.compute import compute_pool, share_compute_pool, stop_compute_pool
from tai42_kit.compute import process_pool as process_pool_module
from tai42_kit.compute.testing import (
    one_compute_worker,
    read_report,
    report_to,
    wait_exit,
)
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tai42_kit.utils.data.jq_library import NO_LIBRARY
from tai42_kit.utils.data.jq_library_provider import pinned
from tai42_kit.utils.data.jq_util import run_jq_first

from tai42_backend_rq import worker_pools

pytestmark = pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")


@pytest.fixture(autouse=True)
def _one_worker() -> Iterator[None]:
    """The helper process inherits no running pool, and starts one of a single worker."""
    with one_compute_worker():
        yield


def _no_report(*, next_within: float) -> None:
    """A progress reporter that drops every report."""


def test_a_forked_work_horse_of_a_fork_guarded_worker_evaluates_jq_in_the_workers_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    horse_read, horse_write = os.pipe()

    def in_horse() -> None:  # pragma: no cover - runs in the work horse
        os.close(horse_read)
        report_to(horse_write, _evaluates_jq)

    monkeypatch.setattr(fork_safety, "share_compute_pool", share_compute_pool)
    monkeypatch.setattr(worker_pools.Worker, "main_work_horse", lambda self, job, queue: in_horse())
    # rq names the worker and the job in the parent's environment as it forks.
    monkeypatch.setenv("RQ_WORKER_ID", "")
    monkeypatch.setenv("RQ_JOB_ID", "")

    read_fd, write_fd = os.pipe()
    helper = os.fork()
    if helper == 0:  # pragma: no cover - the worker process, which exits through os._exit
        code = 1
        try:
            os.close(read_fd)
            code = report_to(write_fd, lambda: _fork_guarded_worker(horse_read, horse_write))
        finally:
            os._exit(code)
    os.close(write_fd)
    os.close(horse_read)
    os.close(horse_write)

    seen = read_report(read_fd, helper)
    assert wait_exit(helper) == 0
    assert seen == {
        "horse": {"reaches": "ComputePoolClient", "value": [2, 4, 6], "own_pool": False},
        "horse_exit": 0,
    }


def _fork_guarded_worker(horse_read: int, horse_write: int) -> object:  # pragma: no cover - the worker process
    """Guard the worker's forks, run its pool once, then fork a work horse; what the horse saw."""
    conn = fakeredis.FakeStrictRedis(server=fakeredis.FakeServer())
    worker = worker_pools.CustomRQWorker([Queue("q", connection=conn)], connection=conn, report_progress=_no_report)
    worker.guard_forks()
    try:
        asyncio.run(compute_pool().run(os.getpid, timeout=WAIT_TIMEOUT_S))
        worker.fork_work_horse(SimpleNamespace(id="j"), "queue")
        os.close(horse_write)
        horse = worker.horse_pid
        seen = read_report(horse_read, horse)
        return {"horse": seen, "horse_exit": wait_exit(horse)}
    finally:
        stop_compute_pool()


def _evaluates_jq() -> object:  # pragma: no cover - runs in the work horse
    with pinned(NO_LIBRARY):
        value = asyncio.run(run_jq_first("[.[] * 2]", [1, 2, 3]))
    return {
        "reaches": type(compute_pool()).__name__,
        "value": value,
        "own_pool": process_pool_module._pool is not None,
    }
