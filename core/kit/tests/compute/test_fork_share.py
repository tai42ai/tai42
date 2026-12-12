"""A process's compute pool shared with the children it forks.

Every test shares inside a forked helper process, so the test session's own process never
shares its pool.
"""

from __future__ import annotations

import asyncio
import ctypes
import errno
import functools
import logging
import multiprocessing
import operator
import os
import select
import signal
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from tai42_kit.compute import (
    ComputePool,
    ComputePoolClient,
    ComputePoolUnavailableError,
    WorkerTraceback,
    compute_pool,
    share_compute_pool,
    stop_compute_pool,
)
from tai42_kit.compute import fork_share as fork_share_module
from tai42_kit.compute import process_pool as process_pool_module
from tai42_kit.compute.job import job_name
from tai42_kit.compute.testing import report_to
from tai42_kit.compute.wire_sockets import wire_sockets
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until, poll_until_blocking

from ..fifo_release import hold_the_reader  # noqa: TID252 shared across the suite's packages
from .descriptor_limit import at_descriptor_limit
from .forked import fork_child, fork_daemonic_child, in_forked_process, report_and_exit
from .held_job import a_job_holding_its_worker

pytestmark = [
    pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning"),
    pytest.mark.usefixtures("pool_of_one_worker"),
]


def _no_result_for(job: str) -> str:
    return (
        f"the process holding the compute pool gave no result for {job}: "
        "it ended, or it could not take or serve the job"
    )


_HELD_JOB = job_name(subprocess.call)


def _worker_pid() -> int:
    return asyncio.run(compute_pool().run(os.getpid, timeout=30))


def _is_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _live_until_let_go(lives: int, let_go: int) -> None:
    """Live until the write end ``let_go`` is closed by the parent; this process's own copy is closed first."""
    os.close(let_go)
    os.read(lives, 1)


def _gone_at_last(pid: int) -> bool:
    """Wait for ``pid`` to be gone: true once it is, an ``AssertionError`` at the bound."""
    poll_until_blocking(lambda: _is_gone(pid))
    return True


def _sharing(body: object) -> object:
    """Share this process's pool, run ``body`` and stop the pool, in a forked helper process."""

    def helper() -> object:
        share_compute_pool()
        try:
            return body()  # type: ignore[operator]
        finally:
            stop_compute_pool()

    return in_forked_process(helper)


def test_a_daemonic_multiprocessing_child_of_a_sharing_process_runs_its_job_in_the_parents_pool() -> None:
    def body() -> object:
        parent_worker = _worker_pid()

        def child() -> object:
            return {
                "daemon": multiprocessing.current_process().daemon,
                "reaches_the_parent": isinstance(compute_pool(), ComputePoolClient),
                "worker": _worker_pid(),
                "sum": asyncio.run(compute_pool().run(operator.add, 20, 22)),
            }

        return {"parent_worker": parent_worker, "child": fork_daemonic_child(child).result()}

    seen = _sharing(body)

    assert seen == {
        "parent_worker": seen["parent_worker"],  # type: ignore[index]
        "child": {"daemon": True, "reaches_the_parent": True, "worker": seen["parent_worker"], "sum": 42},  # type: ignore[index]
    }


def test_a_forked_child_of_a_sharing_process_starts_no_workers_of_its_own() -> None:
    def body() -> object:
        parent_worker = _worker_pid()

        def child() -> object:
            worker = _worker_pid()
            return {
                "worker": worker,
                "own_pool": process_pool_module._pool is not None,
                "children": [process.pid for process in multiprocessing.active_children()],
            }

        return {"parent_worker": parent_worker, "child": fork_child(child).result()}

    seen = _sharing(body)

    assert seen["child"] == {"worker": seen["parent_worker"], "own_pool": False, "children": []}  # type: ignore[index]


def test_a_job_past_its_timeout_in_a_child_raises_timeout_error_and_the_parents_pool_replaces_the_worker() -> None:
    def body() -> object:
        first_worker = _worker_pid()

        def child() -> object:
            try:
                asyncio.run(compute_pool().run(time.sleep, 30, timeout=0.3))
            except TimeoutError as exc:
                raised = str(exc)
            else:
                raised = "nothing"
            return {"raised": raised, "next": _worker_pid()}

        seen = fork_child(child).result()
        return {"first_worker": first_worker, "first_worker_gone": _gone_at_last(first_worker), **seen}  # type: ignore[dict-item]

    seen = _sharing(body)

    assert seen == {
        "first_worker": seen["first_worker"],  # type: ignore[index]
        "first_worker_gone": True,
        "raised": "compute job time.sleep exceeded its 0.3s timeout; its worker was terminated",
        "next": seen["next"],  # type: ignore[index]
    }
    assert seen["next"] != seen["first_worker"]  # type: ignore[index]


def test_cancelling_a_childs_job_terminates_its_worker_in_the_parent() -> None:
    def body() -> object:
        first_worker = _worker_pid()

        def child() -> object:
            async def cancelled() -> dict[str, bool]:
                with tempfile.TemporaryDirectory() as scratch:
                    # The worker is held until the block ends: a cancel that reaches it ends it while it holds.
                    async with a_job_holding_its_worker(compute_pool().run, Path(scratch)) as job:
                        job.cancel()
                        try:
                            await job
                        except asyncio.CancelledError:
                            cancelled = True
                        else:
                            cancelled = False
                        await poll_until(lambda: _is_gone(first_worker))
                        return {"cancelled": cancelled, "first_worker_gone": True}

            return {**asyncio.run(cancelled()), "next": _worker_pid()}

        seen = fork_child(child).result()
        return {"first_worker": first_worker, **seen}  # type: ignore[dict-item]

    seen = _sharing(body)

    assert seen["cancelled"] is True  # type: ignore[index]
    assert seen["first_worker_gone"] is True  # type: ignore[index]
    assert seen["next"] != seen["first_worker"]  # type: ignore[index]


def test_cancelling_a_childs_job_terminates_its_worker_while_a_grandchild_forked_during_the_job_lives() -> None:
    def body() -> object:
        first_worker = _worker_pid()

        def child() -> object:
            async def cancelled_with_a_grandchild() -> bool:
                with tempfile.TemporaryDirectory() as scratch:
                    async with a_job_holding_its_worker(compute_pool().run, Path(scratch)) as job:
                        # The grandchild lives until it is let go, after the worker is gone.
                        lives, let_go = os.pipe()
                        grandchild = fork_child(functools.partial(_live_until_let_go, lives, let_go))
                        os.close(lives)
                        job.cancel()
                        await asyncio.gather(job, return_exceptions=True)
                        await poll_until(lambda: _is_gone(first_worker))
                        os.close(let_go)
                grandchild.result()
                return True

            return asyncio.run(cancelled_with_a_grandchild())

        return fork_child(child).result()

    assert _sharing(body) is True


def test_what_the_job_raises_is_raised_in_the_child_as_itself_with_the_workers_traceback_as_its_cause() -> None:
    def body() -> object:
        def child() -> object:
            try:
                asyncio.run(compute_pool().run(operator.truediv, 1, 0))
            except ZeroDivisionError as exc:
                return {
                    "cause": type(exc.__cause__).__name__,
                    "traceback_names_it": "ZeroDivisionError" in str(exc.__cause__),
                }
            return {"raised": "nothing"}

        return fork_child(child).result()

    assert _sharing(body) == {"cause": WorkerTraceback.__name__, "traceback_names_it": True}


_SYS_PIDFD_OPEN = 434  # the shared system-call table's number, x86_64 and aarch64 alike


class _Parent:
    """This process's parent, whose end is awaited on a pidfd opened while it lives."""

    def __init__(self) -> None:
        """Open a pidfd of the parent, through the system call: some interpreters have no ``os.pidfd_open``."""
        self.pid = os.getppid()
        libc = ctypes.CDLL(None, use_errno=True)
        self._pidfd = libc.syscall(_SYS_PIDFD_OPEN, self.pid, 0)
        if self._pidfd < 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))

    def __enter__(self) -> _Parent:
        return self

    def __exit__(self, *exc: object) -> None:
        os.close(self._pidfd)

    async def ended(self) -> None:
        """Return once the parent's last thread exited, which closed the parent's descriptors first."""
        loop = asyncio.get_running_loop()
        readable = loop.create_future()
        loop.add_reader(self._pidfd, readable.set_result, None)
        try:
            await readable
        finally:
            loop.remove_reader(self._pidfd)


def _ends_its_parent_mid_job(before_the_kill: Callable[[], None]) -> object:
    """In a child of a sharing process: ``before_the_kill()``, end the parent during a job, then run another job."""

    async def outcome(job: Awaitable[object]) -> str:
        try:
            await asyncio.wait_for(job, WAIT_TIMEOUT_S)
        except ComputePoolUnavailableError as exc:
            return str(exc)
        return "ran"

    async def jobs() -> list[str]:
        with _Parent() as parent, tempfile.TemporaryDirectory() as scratch:
            # The parent is killed once the job is in a worker, which holds it until its answer is in: an
            # answer that waited for the job's end never comes.
            async with a_job_holding_its_worker(compute_pool().run, Path(scratch)) as held:
                before_the_kill()
                os.kill(parent.pid, signal.SIGKILL)
                seen = [await outcome(held)]
            # The next job is sent once the parent has closed its sockets.
            await parent.ended()
            seen.append(await outcome(compute_pool().run(operator.add, 1, 1)))
        return seen

    return asyncio.run(jobs())


def test_a_child_whose_sharing_parent_ended_gets_compute_pool_unavailable_error() -> None:
    # A sibling is forked in the sharing process while the child's job runs there.
    def child(pids: int) -> object:
        paused: list[int] = []
        try:
            return _ends_its_parent_mid_job(before_the_kill=lambda: paused.append(_paused_pid_read_from(pids)))
        finally:
            for pid in paused:
                os.kill(pid, signal.SIGKILL)

    assert _a_child_ends_its_sharing_parent(_fork_a_paused_child_once_a_job_is_received, child) == {
        "seen": [
            _no_result_for(_HELD_JOB),
            "the process holding the compute pool is gone; _operator.add cannot run",
        ],
        "sharing_exit": -signal.SIGKILL,
    }


def test_jobs_from_several_children_at_once_each_get_their_own_result() -> None:
    def body() -> object:
        _worker_pid()

        def burst(base: int) -> object:
            async def jobs() -> list[int]:
                return await asyncio.gather(*(compute_pool().run(operator.add, base, i) for i in range(100)))

            return asyncio.run(jobs()) == [base + i for i in range(100)]

        children = [fork_child(lambda base=base: burst(base)) for base in (0, 1000, 2000)]
        return [child.result() for child in children]

    assert _sharing(body) == [True, True, True]


def test_a_childs_job_starts_the_parents_pool_when_the_parent_never_ran_one() -> None:
    def body() -> object:
        before = process_pool_module._pool is not None
        child_worker = fork_child(_worker_pid).result()
        return {"before": before, "child_worker": child_worker, "parent_worker": _worker_pid()}

    seen = _sharing(body)

    assert seen == {"before": False, "child_worker": seen["parent_worker"], "parent_worker": seen["parent_worker"]}  # type: ignore[index]


def test_a_childs_job_after_the_parents_stop_compute_pool_starts_a_fresh_pool() -> None:
    def body() -> object:
        first_worker = _worker_pid()
        stopped = compute_pool()
        stop_compute_pool()
        child_worker = fork_child(_worker_pid).result()
        fresh = compute_pool()
        assert isinstance(fresh, ComputePool)
        return {
            "fresh_pool": fresh is not stopped,
            "child_worker_is_new": child_worker != first_worker,
            "parent_runs_in_it": _worker_pid() == child_worker,
        }

    assert _sharing(body) == {"fresh_pool": True, "child_worker_is_new": True, "parent_runs_in_it": True}


def _loops_whose_run_forever_is(
    run_forever: Callable[[asyncio.AbstractEventLoop, Callable[[], None]], None],
) -> list[asyncio.AbstractEventLoop]:
    """Make every event loop the share's serving thread makes run ``run_forever(loop, its_own_run_forever)``.

    Returns the loops made, in order.
    """
    made: list[asyncio.AbstractEventLoop] = []
    real_new_event_loop = asyncio.events.new_event_loop

    def new_event_loop() -> asyncio.AbstractEventLoop:
        loop = real_new_event_loop()
        if threading.current_thread().name != "compute pool share":
            return loop
        own = loop.run_forever
        loop.run_forever = lambda: run_forever(loop, own)  # type: ignore[method-assign]
        made.append(loop)
        return loop

    asyncio.events.new_event_loop = new_event_loop  # type: ignore[assignment]
    return made


def _socket_pairs_made() -> list[tuple[socket.socket, socket.socket]]:
    """Note every socket pair made from now on, the share's rendezvous and its loop's own; the pairs made."""
    made: list[tuple[socket.socket, socket.socket]] = []
    real_socketpair = socket.socketpair

    def socketpair(*args: object) -> tuple[socket.socket, socket.socket]:
        pair = real_socketpair(*args)  # type: ignore[arg-type]
        made.append(pair)
        return pair

    socket.socketpair = socketpair  # type: ignore[assignment]
    return made


def test_a_share_whose_loop_cannot_run_raises_at_its_start_and_leaves_nothing_open() -> None:
    def cannot_run(loop: asyncio.AbstractEventLoop, own: Callable[[], None]) -> None:
        raise RuntimeError("Cannot run the event loop while another loop is running")

    def body() -> object:
        loops = _loops_whose_run_forever_is(cannot_run)
        pairs = _socket_pairs_made()
        try:
            fork_share_module.PoolShare(process_pool_module._own_pool)
        except ComputePoolUnavailableError as exc:
            raised = f"{exc}; cause {type(exc.__cause__).__name__}: {exc.__cause__}"
        else:
            raised = "nothing"
        return {
            "raised": raised,
            "ends_left_open": sum(end.fileno() != -1 for pair in pairs for end in pair),
            "loops_closed": [loop.is_closed() for loop in loops],
        }

    assert in_forked_process(body) == {
        "raised": "the compute pool's share did not start serving; "
        "cause RuntimeError: Cannot run the event loop while another loop is running",
        "ends_left_open": 0,
        "loops_closed": [True],
    }


def _failed_share() -> dict[str, object]:
    """Call ``share_compute_pool()``, expecting it to raise; what it raised, and what it left behind."""
    pairs = _socket_pairs_made()
    try:
        share_compute_pool()
    except ComputePoolUnavailableError as exc:
        cause = exc.__cause__
        # An OSError is named by its error alone: the file it names depends on which call ran out.
        told = f"[Errno {cause.errno}] {cause.strerror}" if isinstance(cause, OSError) else cause
        raised = f"{exc}; cause {type(cause).__name__}: {told}"
    else:
        raised = "nothing"
    lock_free = process_pool_module._lock.acquire(blocking=False)
    if lock_free:
        process_pool_module._lock.release()
    return {
        "raised": raised,
        "ends_left_open": sum(end.fileno() != -1 for pair in pairs for end in pair),
        "lock_free": lock_free,
        "shared": process_pool_module._share is not None,
    }


def test_a_share_started_while_the_process_has_no_descriptor_free_raises_and_leaves_nothing_then_a_share_serves() -> (
    None
):
    def body() -> object:
        opened = len(os.listdir("/proc/self/fd"))
        recorded = set(wire_sockets._held)
        with at_descriptor_limit():
            failed = _failed_share()
        left = {
            "descriptors": len(os.listdir("/proc/self/fd")) - opened,
            "recorded": len(set(wire_sockets._held) ^ recorded),
        }
        share_compute_pool()
        try:
            child = fork_child(lambda: asyncio.run(compute_pool().run(operator.add, 20, 22, timeout=30)))
            return {"failed": failed, "left": left, "child_job": child.result()}
        finally:
            stop_compute_pool()

    assert in_forked_process(body) == {
        "failed": {
            "raised": "the compute pool's share did not start serving; cause OSError: [Errno 24] Too many open files",
            "ends_left_open": 0,
            "lock_free": True,
            "shared": False,
        },
        "left": {"descriptors": 0, "recorded": 0},
        "child_job": 42,
    }


def test_a_share_whose_loop_cannot_be_made_raises_at_its_start_and_leaves_nothing_open() -> None:
    def cannot_make() -> asyncio.AbstractEventLoop:
        raise OSError(errno.EMFILE, "Too many open files")

    def body() -> object:
        asyncio.events.new_event_loop = cannot_make  # type: ignore[assignment]
        return _failed_share()

    assert in_forked_process(body, timeout=WAIT_TIMEOUT_S) == {
        "raised": "the compute pool's share did not start serving; cause OSError: [Errno 24] Too many open files",
        "ends_left_open": 0,
        "lock_free": True,
        "shared": False,
    }


def test_a_share_whose_thread_cannot_start_raises_at_its_start_and_leaves_nothing_open() -> None:
    class CannotStart(threading.Thread):
        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    def body() -> object:
        fork_share_module.threading.Thread = CannotStart  # type: ignore[misc]
        return _failed_share()

    assert in_forked_process(body, timeout=WAIT_TIMEOUT_S) == {
        "raised": "the compute pool's share did not start serving; cause RuntimeError: can't start new thread",
        "ends_left_open": 0,
        "lock_free": True,
        "shared": False,
    }


def test_a_serving_loop_that_ends_with_a_childs_job_in_flight_ends_that_job_and_leaves_nothing_pending() -> None:
    def ends_when_stopped(loop: asyncio.AbstractEventLoop, own: Callable[[], None]) -> None:
        own()
        raise RuntimeError("the serving loop failed")

    def body() -> object:
        loops = _loops_whose_run_forever_is(ends_when_stopped)
        share_compute_pool()
        try:
            (serving_thread,) = (thread for thread in threading.enumerate() if thread.name == "compute pool share")
            with tempfile.TemporaryDirectory() as scratch:
                release = Path(scratch) / "release"
                os.mkfifo(release)

                def child() -> object:
                    try:
                        asyncio.run(
                            asyncio.wait_for(compute_pool().run(subprocess.call, ["cat", str(release)]), WAIT_TIMEOUT_S)
                        )
                    except Exception as exc:  # what the child's job ends in is the report
                        return f"{type(exc).__name__}: {exc}"
                    return "ran"

                in_flight = fork_child(child)
                # The loop stops once the child's job holds a worker.
                end = asyncio.run(hold_the_reader(release))
                try:
                    loops[0].call_soon_threadsafe(loops[0].stop)
                    outcome = in_flight.result()
                finally:
                    os.close(end)
            serving_thread.join(WAIT_TIMEOUT_S)
            return {
                "child": outcome,
                "serving_thread_ended": not serving_thread.is_alive(),
                "loop_closed": loops[0].is_closed(),
                "tasks_pending": sum(not task.done() for task in asyncio.all_tasks(loops[0])),
            }
        finally:
            stop_compute_pool()

    assert in_forked_process(body) == {
        "child": f"ComputePoolUnavailableError: {_no_result_for(_HELD_JOB)}",
        "serving_thread_ended": True,
        "loop_closed": True,
        "tasks_pending": 0,
    }


def test_a_serving_loop_that_ends_logs_the_error_and_a_childs_next_job_finds_the_pool_gone() -> None:
    def ends_after_serving(loop: asyncio.AbstractEventLoop, own: Callable[[], None]) -> None:
        loop.call_later(0.1, loop.stop)
        own()
        raise RuntimeError("the serving loop failed")

    def body() -> object:
        _loops_whose_run_forever_is(ends_after_serving)
        logged: list[logging.LogRecord] = []
        handler = logging.Handler()
        handler.emit = logged.append  # type: ignore[method-assign]
        logging.getLogger(fork_share_module.__name__).addHandler(handler)
        share_compute_pool()
        try:
            share = process_pool_module._share
            assert share is not None
            poll_until_blocking(lambda: share._server._serving_end.fileno() == -1)

            def child() -> object:
                try:
                    asyncio.run(asyncio.wait_for(compute_pool().run(operator.add, 1, 1), WAIT_TIMEOUT_S))
                except ComputePoolUnavailableError as exc:
                    return str(exc)
                return "ran"

            return {
                "logged": [
                    [record.levelname, record.getMessage(), str(record.exc_info[1] if record.exc_info else None)]
                    for record in logged
                ],
                "serving_end_closed": share._server._serving_end.fileno() == -1,
                "child": fork_child(child).result(),
            }
        finally:
            stop_compute_pool()

    assert in_forked_process(body) == {
        "logged": [["ERROR", "the compute pool's share stopped serving", "the serving loop failed"]],
        "serving_end_closed": True,
        "child": "the process holding the compute pool is gone; _operator.add cannot run",
    }


# Set first in a child ``_fork_a_paused_child`` forks, which never forks again.
_IN_PAUSED_CHILD = False


def _fork_a_paused_child(forks: list[int], pid_to: int | None = None) -> None:
    """Fork, once per ``forks``, a child that only pauses until killed; its pid goes to ``forks`` and ``pid_to``."""
    global _IN_PAUSED_CHILD
    if _IN_PAUSED_CHILD or forks:
        return
    forks.append(0)  # counted before the fork
    child = os.fork()
    if child == 0:  # pragma: no cover - runs in the child, which exits through os._exit
        _IN_PAUSED_CHILD = True
        try:
            signal.alarm(60)
            signal.pause()
        finally:
            os._exit(0)
    forks[0] = child
    if pid_to is not None:
        os.write(pid_to, f"{child}\n".encode())


def _fork_from_another_thread(forks: list[int], pid_to: int | None = None) -> threading.Thread:
    """Start a thread that runs ``_fork_a_paused_child(forks, pid_to)``; the thread, for a caller that waits for it."""
    thread = threading.Thread(target=_fork_a_paused_child, args=(forks, pid_to))
    thread.start()
    return thread


def _ended(thread: threading.Thread) -> None:
    """Wait for ``thread`` to end, within the wait bound."""
    thread.join(WAIT_TIMEOUT_S)
    assert not thread.is_alive(), f"{thread.name} did not end within {WAIT_TIMEOUT_S}s"


def _paused_pid_read_from(pids: int) -> int:
    """The pid a paused child forked in the sharing process wrote to ``pids``."""
    ready, _, _ = select.select([pids], [], [], WAIT_TIMEOUT_S)
    assert ready, "no paused child was forked"
    return int(os.read(pids, 64).split()[0])


def _fork_a_paused_child_once_a_job_is_received(pid_to: int) -> None:
    """Make ``recvmsg`` fork a paused child, its pid written to ``pid_to``, once it received a job's socket.

    The fork is asked of another thread while the received socket is in hand; the wire's lock lands it as soon as
    the receiving lets it, with the socket on the wire's record.
    """
    forks: list[int] = []
    receive = socket.socket.recvmsg

    def receive_then_fork(end: socket.socket, *args: object) -> tuple[bytes, list[tuple[int, int, bytes]], int, object]:
        received = receive(end, *args)  # type: ignore[arg-type]
        if received[1]:
            _fork_from_another_thread(forks, pid_to)
        return received

    socket.socket.recvmsg = receive_then_fork  # type: ignore[method-assign,assignment]


def _a_child_ends_its_sharing_parent(arm: Callable[[int], None], child: Callable[[int], object]) -> object:
    """What ``child(pids)`` returned, run in a child of a sharing process it ends.

    The sharing process calls ``arm(pid_to)`` before it shares its pool, runs a job in it, forks
    the child and waits to be killed. A paused child forked in the sharing process writes its pid
    to ``pid_to``, which the child reads on ``pids``.
    """

    def body() -> object:
        # The sharing process is killed by its child, so the child reports to this process directly.
        reports, report_to_end = os.pipe()
        pids, pid_to = os.pipe()
        sharing = os.fork()
        if sharing == 0:  # pragma: no cover - the sharing process, killed by its child
            try:
                os.close(reports)
                arm(pid_to)
                share_compute_pool()
                _worker_pid()
                if os.fork() == 0:
                    code = 1
                    try:
                        code = report_to(report_to_end, lambda: child(pids))
                    finally:
                        os._exit(code)
                os.close(report_to_end)
                time.sleep(30)
            finally:
                os._exit(1)
        os.close(report_to_end)
        os.close(pid_to)
        try:
            seen, sharing_exit = report_and_exit(reports, sharing)
            return {"seen": seen, "sharing_exit": sharing_exit}
        finally:
            os.close(pids)

    return in_forked_process(body)


def _a_job_as_the_sharing_parent_is_killed(before_the_kill: Callable[[], None]) -> dict[str, object]:
    """Run a job in the parent's pool, then ``before_the_kill()`` and kill the parent once a worker runs the job; how
    the job ended."""

    async def job() -> dict[str, object]:
        with tempfile.TemporaryDirectory() as scratch:
            # The worker holds the job until its answer is in: an answer that waited for the job's end never comes.
            async with a_job_holding_its_worker(compute_pool().run, Path(scratch)) as held:
                before_the_kill()
                os.kill(os.getppid(), signal.SIGKILL)
                try:
                    await asyncio.wait_for(held, WAIT_TIMEOUT_S)
                except ComputePoolUnavailableError as exc:
                    ended = str(exc)
                except TimeoutError:
                    ended = f"no reply within {WAIT_TIMEOUT_S} s"
                else:
                    ended = "ran"
        return {"job": ended}

    return asyncio.run(job())


_KILLED_MID_JOB = {
    "seen": {"job": _no_result_for(_HELD_JOB)},
    "sharing_exit": -signal.SIGKILL,
}


def test_a_grandchild_forked_by_another_thread_while_a_job_is_sent_leaves_a_killed_parents_job_failing_at_once() -> (
    None
):
    # The child's call to ``socket.send_fds`` waits for another thread to fork, so the fork lands
    # while the job holds both ends of its socket pair.
    def child(pids: int) -> object:
        forks: list[int] = []
        send = socket.send_fds

        def send_after_a_fork(*args: object, **kwargs: object) -> int:
            _ended(_fork_from_another_thread(forks))
            return send(*args, **kwargs)  # type: ignore[arg-type]

        socket.send_fds = send_after_a_fork  # type: ignore[assignment]
        try:
            return _a_job_as_the_sharing_parent_is_killed(before_the_kill=lambda: None)
        finally:
            socket.send_fds = send
            for fork in forks:
                os.kill(fork, signal.SIGKILL)
                os.waitpid(fork, 0)

    assert _a_child_ends_its_sharing_parent(lambda pid_to: None, child) == _KILLED_MID_JOB


def test_a_child_forked_by_another_thread_while_a_job_is_received_leaves_that_job_failing_at_once() -> None:
    def child(pids: int) -> object:
        # The paused child has landed before the parent is killed.
        paused: list[int] = []
        try:
            return _a_job_as_the_sharing_parent_is_killed(
                before_the_kill=lambda: paused.append(_paused_pid_read_from(pids))
            )
        finally:
            for pid in paused:
                os.kill(pid, signal.SIGKILL)

    assert _a_child_ends_its_sharing_parent(_fork_a_paused_child_once_a_job_is_received, child) == _KILLED_MID_JOB


def test_a_child_forked_while_the_share_starts_leaves_a_later_childs_job_failing_once_the_parent_ended() -> None:
    # The share's serving thread starts once its starter forked, so the fork lands while the
    # share's two ends exist and the process does not share yet.
    def arm(pid_to: int) -> None:
        forks: list[int] = []
        start = threading.Thread.start

        def start_after_a_fork(thread: threading.Thread) -> None:
            if thread.name == "compute pool share":
                _fork_a_paused_child(forks, pid_to)
            start(thread)

        threading.Thread.start = start_after_a_fork  # type: ignore[method-assign]

    def child(pids: int) -> object:
        async def job() -> str:
            with _Parent() as parent:
                os.kill(parent.pid, signal.SIGKILL)
                # The job is sent once the parent has closed its sockets, the serving end among them.
                await parent.ended()
            try:
                await asyncio.wait_for(compute_pool().run(operator.add, 1, 1, timeout=10), WAIT_TIMEOUT_S)
            except ComputePoolUnavailableError as exc:
                return str(exc)
            except TimeoutError:
                return f"no reply within {WAIT_TIMEOUT_S} s"
            return "ran"

        try:
            return asyncio.run(job())
        finally:
            os.kill(_paused_pid_read_from(pids), signal.SIGKILL)

    assert _a_child_ends_its_sharing_parent(arm, child) == {
        "seen": "the process holding the compute pool is gone; _operator.add cannot run",
        "sharing_exit": -signal.SIGKILL,
    }
