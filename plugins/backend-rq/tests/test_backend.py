"""RqBackend: the launch dispatch to worker/beat/dashboard, and what the shared
lifecycle does around each of them.

The dispatch, the readiness gate and the shutdown wiring are the base's and are
proven in kit; what is asserted here is the RQ binding hanging off them — the
subcommand map, the argv the dashboard publishes, and the beat's and the worker
runtime's off-loop run and stop seen end to end through ``launch``.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from typing import Any

import click
import fakeredis
import pytest
from tai42_contract.backend.runtime import ExecutionMode
from tai42_kit.backend import DRAIN_MARGIN_SECONDS
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until

from tai42_backend_rq import backend as backend_module
from tai42_backend_rq import beat
from tai42_backend_rq import worker as worker_module
from tai42_backend_rq.backend import RqBackend, RqBeatRuntime, RqDashboardRuntime

from .conftest import FakeRedisConn, FakeRqWorker

# The registration decorator's static type is a union (decorator-or-class);
# at runtime the stub app returns the class unchanged.
_RqBackendCls: Any = RqBackend


@pytest.fixture
def backend() -> Any:
    return _RqBackendCls()


# --- dispatch -----------------------------------------------------------------


def test_the_backend_declares_the_three_rq_runtimes():
    assert _RqBackendCls.label == "rq"
    assert dict(_RqBackendCls.runtimes) == {
        "worker": worker_module.RqWorkerRuntime,
        "beat": RqBeatRuntime,
        "dashboard": RqDashboardRuntime,
    }


async def test_launch_requires_a_subcommand(backend):
    with pytest.raises(ValueError, match="rq launch requires a subcommand: worker, beat, dashboard"):
        await backend.launch([])


async def test_launch_unknown_subcommand_names_the_declared_runtimes(backend):
    with pytest.raises(ValueError, match="Unknown rq launch subcommand 'flower'"):
        await backend.launch(["flower"])


async def test_launch_worker_rejects_unknown_options(backend):
    """Parsed before anything starts: an unknown option never reaches a worker."""
    with pytest.raises(click.UsageError):
        await backend.launch(["worker", "--frobnicate"])


# --- the beat, end to end through launch --------------------------------------


@pytest.fixture
def beat_server(monkeypatch: pytest.MonkeyPatch) -> fakeredis.FakeRedis:
    """The store the beat's own connection is given."""
    server = fakeredis.FakeRedis()
    monkeypatch.setattr(backend_module, "rq_redis_connection", lambda url: server)
    monkeypatch.setattr(backend_module, "setup_loghandlers", lambda level: None)
    return server


def _scheduler_keys(server: fakeredis.FakeRedis) -> list[Any]:
    return [server.hgetall(key) for key in server.scan_iter("rq:scheduler_instance:*")]


@pytest.mark.filterwarnings("ignore:datetime.datetime.utcnow:DeprecationWarning")
async def test_launch_beat_runs_off_the_loop_and_a_cancelled_launch_ends_it_at_its_next_pass(
    backend: Any, beat_server: fakeredis.FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads: set[threading.Thread] = set()
    enqueue_jobs = beat.HostedScheduler.enqueue_jobs

    def _enqueue_jobs(self: beat.HostedScheduler) -> Any:
        threads.add(threading.current_thread())
        return enqueue_jobs(self)

    monkeypatch.setattr(beat.HostedScheduler, "enqueue_jobs", _enqueue_jobs)

    task = asyncio.create_task(backend.launch(["beat", "--interval", "0.05"]))
    # The loop is free while the beat passes: this wait runs on it.
    await poll_until(lambda: bool(threads))

    [thread] = threads
    assert thread is not threading.main_thread()
    assert thread.name == "tai-backend-rq-beat"
    assert backend.drain_timeout == 0.05 + DRAIN_MARGIN_SECONDS

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)

    await asyncio.to_thread(thread.join, WAIT_TIMEOUT_S)
    assert not thread.is_alive()
    assert beat_server.get("rq:scheduler_lock") is None
    [registered] = _scheduler_keys(beat_server)
    assert b"death" in registered


async def test_a_beat_asked_to_stop_before_it_ran_makes_no_pass(beat_server: fakeredis.FakeRedis) -> None:
    runtime = RqBeatRuntime.from_args(["-i", "30"])
    runtime.bind_progress(lambda *, next_within: None)
    await runtime.build()
    runtime.request_drain()
    runtime.request_drain()

    await asyncio.wait_for(asyncio.to_thread(runtime.run_blocking), timeout=WAIT_TIMEOUT_S)
    await runtime.aclose()

    assert beat_server.get("rq:scheduler_lock") is None


@pytest.mark.parametrize(("args", "window"), [([], 1.0), (["-i", "12.5"], 12.5)], ids=["default", "interval-given"])
def test_the_beats_window_is_the_sleep_between_its_passes(args: list[str], window: float) -> None:
    assert RqBeatRuntime.from_args(args).drain_window == window


async def test_launch_beat_rejects_unknown_options_before_anything_starts(backend: Any) -> None:
    with pytest.raises(click.UsageError):
        await backend.launch(["beat", "--frobnicate"])


# --- the dashboard ------------------------------------------------------------


async def test_launch_dashboard_runs_the_dashboard_cli(backend, monkeypatch):
    import rq_dashboard.cli as dashboard_cli

    seen_argv: list[list[str]] = []
    monkeypatch.setattr(sys, "argv", list(sys.argv))
    monkeypatch.setattr(dashboard_cli, "run", lambda: seen_argv.append(list(sys.argv)))

    await backend.launch(["dashboard", "--port", "9181"])
    assert seen_argv == [["rq-dashboard", "--port", "9181"]]


async def test_the_dashboard_blocks_the_loop_on_purpose(backend, monkeypatch):
    """The dashboard runs rq-dashboard's command whole, on the loop's own thread."""
    import rq_dashboard.cli as dashboard_cli

    threads: list[threading.Thread] = []
    monkeypatch.setattr(sys, "argv", list(sys.argv))
    monkeypatch.setattr(dashboard_cli, "run", lambda: threads.append(threading.current_thread()))
    assert RqDashboardRuntime.mode is ExecutionMode.inline

    await backend.launch(["dashboard"])
    assert threads == [threading.main_thread()]


# --- the worker runtime, end to end through launch -----------------------------


@pytest.fixture
def launched_worker(monkeypatch) -> tuple[Any, Any]:
    """The engine objects ``build`` hands back, with the real construction (and
    its Redis connection) stubbed out."""
    worker = FakeRqWorker()
    conn = FakeRedisConn()
    monkeypatch.setattr(worker_module, "_build_worker", lambda *args: (worker, conn))
    return worker, conn


async def test_launch_worker_runs_the_work_loop_on_a_daemon_thread(backend, launched_worker):
    """The blocking loop must leave the serving loop free: the app's worker-bus
    subscription lives there, and a starved loop delivers no fleet op."""
    worker, _conn = launched_worker

    task = asyncio.create_task(backend.launch(["worker", "--pool", "solo"]))
    async with asyncio.timeout(5):
        while worker.work_thread is None:
            await asyncio.sleep(0.005)

    assert worker.work_thread is not threading.main_thread()
    # Daemon, so a wedged engine cannot hold the process open past teardown.
    assert worker.work_thread.daemon
    assert worker.work_thread.name == "tai-backend-rq-worker"
    assert not task.done()
    assert worker.work_kwargs == {"burst": False, "logging_level": "INFO", "with_scheduler": True}

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_launch_worker_drains_warm_on_cancellation(backend, launched_worker):
    """A recycle cancels the launch; the base then requests the drain and awaits
    the work loop's own exit before the cancellation is re-raised — and the
    drain never goes through rq's signal-rebinding ``request_stop``."""
    worker, conn = launched_worker

    task = asyncio.create_task(backend.launch(["worker", "--pool", "solo"]))
    async with asyncio.timeout(5):
        while worker.work_thread is None:
            await asyncio.sleep(0.005)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert worker._stop_requested is True
    assert worker.stop_requests == []
    assert conn.closed


async def test_launch_worker_returns_when_the_work_loop_exits(backend, launched_worker):
    """Burst mode: the loop returns on its own, and the connection is released
    on that path too."""
    worker, conn = launched_worker
    worker._stop_requested = True

    await backend.launch(["worker", "--pool", "solo", "--burst"])

    assert worker.work_kwargs == {"burst": True, "logging_level": "INFO", "with_scheduler": True}
    assert conn.closed


def test_the_workers_drain_window_tracks_the_live_task_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """A warm drain waits for the running job, so the window is the job
    budget — read LIVE, so a settings epoch that widens ``RQ_TASK_TIMEOUT`` widens
    the drain with it instead of abandoning a work-horse it should have waited for."""
    from tai42_kit.settings import reset_all_settings

    from tai42_backend_rq.settings import rq_settings

    runtime = worker_module.RqWorkerRuntime.from_args([])
    assert runtime.drain_window == float(rq_settings().task_timeout)

    monkeypatch.setenv("RQ_TASK_TIMEOUT", "900")
    reset_all_settings()
    try:
        assert runtime.drain_window == 900.0
    finally:
        monkeypatch.delenv("RQ_TASK_TIMEOUT", raising=False)
        reset_all_settings()
