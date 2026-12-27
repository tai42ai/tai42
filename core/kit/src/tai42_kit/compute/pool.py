"""``ComputePool`` — CPU-bound jobs in worker processes, awaited from an event loop.

A job runs in a separate interpreter (start method ``spawn``), so a job that holds its GIL
leaves the caller's event loop free. A job is a picklable callable (a module-level function)
and picklable arguments; it crosses to the worker and back as a :mod:`~tai42_kit.compute.job`
payload, so what the job raises, importing its module included, comes back as its own outcome.

A job's ``timeout`` counts from the moment a worker takes it up (time spent waiting for a free
worker is not counted). When it runs out, the worker is terminated at once, whether the job runs
Python code or sits inside a C call, a fresh worker replaces it, and the caller gets
``TimeoutError``. Cancelling the awaiting task terminates the job's worker the same way. Neither
touches another job: a worker that finished the job meanwhile, and took the next one, runs on.

The pool's process must run OS threads: the pool's own threads wait on its workers, which a
process a prelude reshaped does not let them do. Such a process runs its jobs in a pool host
(:func:`~tai42_kit.compute.process_pool.compute_pool`).
"""

from __future__ import annotations

import asyncio
import multiprocessing.connection
import multiprocessing.context
import multiprocessing.util
import os
import signal
import threading
import weakref
from collections.abc import Callable
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool

from pebble import ProcessExpired, ProcessPool
from tai42_contract.backend import PROCESS_PRELUDE_ENV

from tai42_kit.compute.errors import ComputePoolUnavailableError, ComputeWorkerLostError
from tai42_kit.compute.job import JobOutcome, job_name, outcome_value, pack, run_job
from tai42_kit.compute.worker_ends import JobEndingProcessPool

_STOPPED_BEFORE_THE_JOB_FINISHED = "the compute pool stopped before the job finished"
_BROKE_BEFORE_THE_JOB_FINISHED = "the compute pool broke before the job finished"

# How often a running pool asks the library whether its pool failed.
_BREAK_CHECK_SECONDS = 0.1


class _PipeRecordingContext(multiprocessing.context.SpawnContext):
    """The ``spawn`` context a library pool is made with; it records every pipe the library makes through it.

    A child forked from the pool's process closes its copies of those pipes' ends (:func:`_close_pool_pipes`):
    the library's sending thread blocks writing a job larger than a pipe's buffer, and gets its error only once no
    process holds the pipe's reading end, so a copy a forked child kept would hold that thread, and the end of the
    library pool, which joins it, until the child exits.
    """

    def __init__(self) -> None:
        super().__init__()
        self.pipe_ends: list[multiprocessing.connection.Connection] = []

    def Pipe(  # noqa: N802 - the multiprocessing context's method name
        self, duplex: bool = True
    ) -> tuple[multiprocessing.connection.Connection, multiprocessing.connection.Connection]:
        with _pipes_lock:
            ends = super().Pipe(duplex)
            self.pipe_ends.extend(ends)
        return ends


# A fork waits while a pipe is made and recorded, so a forked child's record holds every pipe it copied.
_pipes_lock = threading.Lock()
_pool_contexts: weakref.WeakSet[_PipeRecordingContext] = weakref.WeakSet()


def _close_pool_pipes() -> None:
    """In a forked child: close the child's copies of every pipe end a library pool made in its parent."""
    _pipes_lock.release()
    for context in list(_pool_contexts):
        for end in context.pipe_ends:
            end.close()


os.register_at_fork(before=_pipes_lock.acquire, after_in_parent=_pipes_lock.release, after_in_child=_close_pool_pipes)


class ComputePool:
    """A pool of ``workers`` worker processes running picklable jobs.

    A worker that ran ``max_tasks`` jobs exits between jobs and a fresh one replaces it, so
    nothing a long-lived worker accumulates outlives that many jobs; a job in flight is never
    interrupted by it. ``start`` launches the workers and ``stop`` ends them; a pool runs once. ``run`` on a pool
    that is not running raises :class:`~tai42_kit.compute.errors.ComputePoolUnavailableError`:
    a job never runs anywhere but in a worker. A running pool the library reports failed (:attr:`broken`) is ended
    within a tenth of a second: every job it still holds, sent to a worker or not, raises that error at once and its
    workers end; it stays broken, refuses later jobs and does not start again. A running pool is stopped when its
    process exits through the interpreter or through ``multiprocessing``'s child exit. The pool's process must
    run OS threads (:meth:`runs_in_this_process`).
    """

    def __init__(self, workers: int, max_tasks: int) -> None:
        """Size the pool at ``workers`` processes, each replaced after ``max_tasks`` jobs (both at least one).

        Nothing starts until :meth:`start`.
        """
        if workers < 1:
            raise ValueError(f"a compute pool needs at least one worker, got {workers}")
        if max_tasks < 1:
            raise ValueError(f"a compute pool worker needs to run at least one job, got {max_tasks}")
        self._workers = workers
        self._max_tasks = max_tasks
        self._lock = threading.Lock()
        self._pool: ProcessPool | None = None
        self._stopped = False
        self._broke = False
        # The futures the callers of the jobs the running pool holds wait on. Whoever takes a future out of this
        # set under the lock settles it: the library's outcome of its job, or the pool's end.
        self._held: set[Future[JobOutcome]] = set()
        self._exit_stop: multiprocessing.util.Finalize | None = None
        self._stopping = threading.Event()
        self._break_watch: threading.Thread | None = None

    @property
    def workers(self) -> int:
        """The number of worker processes the pool runs."""
        return self._workers

    @property
    def broken(self) -> bool:
        """Whether the library reported the running pool failed, as it does once an idle worker died.

        A broken pool refuses every job. A pool not started, or stopped before it broke, is not broken.
        """
        with self._lock:
            pool = self._pool
            broke = self._broke
        # ``active`` is false once the library put a running pool into its error state.
        return broke or (pool is not None and not pool.active)

    @staticmethod
    def runs_in_this_process() -> bool:
        """Whether a pool can run in this process: its threads are OS threads, no prelude reshaped them.

        A process started through a process prelude
        (:data:`~tai42_contract.backend.PROCESS_PRELUDE_ENV` names one) cannot run one.
        """
        return not os.environ.get(PROCESS_PRELUDE_ENV)

    def start(self) -> None:
        """Launch the worker processes.

        Raises ``RuntimeError`` when the pool is already running, and
        :class:`~tai42_kit.compute.errors.ComputePoolUnavailableError` when it was stopped, when it
        broke, or when no pool can run in this process (:meth:`runs_in_this_process`).
        """
        if not self.runs_in_this_process():
            raise ComputePoolUnavailableError(
                "a compute pool cannot run in a process its prelude reshaped; its jobs run in a pool host "
                "(compute_pool())"
            )
        with self._lock:
            if self._stopped:
                raise ComputePoolUnavailableError("the compute pool was stopped; a stopped pool does not start again")
            if self._broke or (self._pool is not None and not self._pool.active):
                raise ComputePoolUnavailableError("the compute pool broke; a broken pool does not start again")
            if self._pool is not None:
                raise RuntimeError("the compute pool is already running")
            context = _PipeRecordingContext()
            _pool_contexts.add(context)
            pool = JobEndingProcessPool(
                max_workers=self._workers,
                max_tasks=self._max_tasks,
                initializer=_terminate_on_sigterm,
                context=context,
            )
            # ``active`` starts a created pool's workers and its manager threads.
            if not pool.active:
                raise ComputePoolUnavailableError("the compute pool's workers did not start")
            self._pool = pool
            # Priority 0 runs at the top of the stdlib's exit function, before it joins a
            # process's children, which include this pool's workers.
            self._exit_stop = multiprocessing.util.Finalize(self, self.stop, exitpriority=0)
            self._break_watch = threading.Thread(
                target=self._watch_for_break, args=(pool,), name="compute-pool-break-watch", daemon=True
            )
            self._break_watch.start()

    def stop(self) -> None:
        """End the worker processes; a job still pending or running raises in its caller.

        Stopping a pool that never started only marks it stopped.
        """
        with self._lock:
            exit_stop, self._exit_stop = self._exit_stop, None
            self._stopped = True
        if exit_stop is not None:
            exit_stop.cancel()
        self._stopping.set()
        self._end(broke=False)
        # A watch ending a broken pool has its workers ended once it returns.
        watch = self._break_watch
        if watch is not None and watch is not threading.current_thread():
            watch.join()

    def _watch_for_break(self, pool: ProcessPool) -> None:
        """End the pool once the library reports ``pool`` failed.

        The library fails only the jobs it took from its queue; the end fails every job the pool holds.
        """
        while not self._stopping.wait(_BREAK_CHECK_SECONDS):
            if not pool.active:
                self._end(broke=True)
                return

    def _end(self, *, broke: bool) -> None:
        """Fail every job the running pool holds, then end its library pool; nothing to do when none runs.

        ``broke`` says why it ends: it failed, or it was stopped.
        """
        reason = _BROKE_BEFORE_THE_JOB_FINISHED if broke else _STOPPED_BEFORE_THE_JOB_FINISHED
        with self._lock:
            pool, self._pool = self._pool, None
            if pool is None:
                return
            self._broke = broke
            held, self._held = self._held, set()
        for future in held:
            _fail(future, ComputePoolUnavailableError(reason))
        pool.stop()
        pool.join()

    async def run[T, *Ts](self, fn: Callable[[*Ts], T], /, *args: *Ts, timeout: float | None = None) -> T:
        """Run ``fn(*args)`` in a worker process and return its result.

        An exception ``fn`` raises is raised here as itself, the worker's traceback chained as its
        cause (:class:`~tai42_kit.compute.errors.WorkerTraceback`); one that cannot be rebuilt here
        raises :class:`~tai42_kit.compute.errors.ComputeJobFailedError` carrying its type and
        message, with the same cause. A job whose module fails to import in the worker raises
        that import error the same way. ``timeout`` (seconds, ``None`` for none) bounds the
        job once a worker takes it up: past it the worker is terminated at once and
        ``TimeoutError`` is raised; nothing the job itself started is cleaned up. A worker that
        ends while running the job raises
        :class:`~tai42_kit.compute.errors.ComputeWorkerLostError`; a pool that is not running, or
        broke, raises :class:`~tai42_kit.compute.errors.ComputePoolUnavailableError`. An argument
        or a result that cannot be pickled raises the pickling error.
        """
        name = job_name(fn)
        return outcome_value(await self.run_packed(pack(fn, args), name, timeout=timeout), name)

    async def run_packed(self, payload: bytes, name: str, *, timeout: float | None = None) -> JobOutcome:
        """Run a packed job (:func:`~tai42_kit.compute.job.pack`) in a worker and return its outcome.

        Raises what :meth:`run` raises for the pool's own failures (``TimeoutError``,
        :class:`~tai42_kit.compute.errors.ComputeWorkerLostError`,
        :class:`~tai42_kit.compute.errors.ComputePoolUnavailableError`), naming ``name``;
        cancelling the awaiting task terminates the job's worker.
        """
        future = self._schedule(payload, name, timeout)
        try:
            return await asyncio.wrap_future(future)
        except Exception as exc:
            if isinstance(exc, TimeoutError):
                raise TimeoutError(
                    f"compute job {name} exceeded its {timeout}s timeout; its worker was terminated"
                ) from exc
            if isinstance(exc, ProcessExpired):
                raise ComputeWorkerLostError(
                    f"the worker running compute job {name} ended with exit code {exc.exitcode}"
                ) from exc
            if isinstance(exc, BrokenProcessPool):
                raise ComputePoolUnavailableError(f"the compute pool broke while running {name}") from exc
            raise

    def _schedule(self, payload: bytes, name: str, timeout: float | None) -> Future[JobOutcome]:
        """Hand the job to the library pool; the future returned is the pool's, settled from the library's own."""
        with self._lock:
            pool = self._pool
            if pool is None:
                state = "was stopped" if self._stopped else "broke" if self._broke else "is not started"
                raise ComputePoolUnavailableError(f"the compute pool {state}; {name} cannot run")
            try:
                job = pool.schedule(run_job, args=(payload,), timeout=timeout)
            except RuntimeError as exc:
                # The library refuses a job once its pool broke (a manager thread died).
                raise ComputePoolUnavailableError(f"the compute pool cannot run {name}: {exc}") from exc
            future: Future[JobOutcome] = Future()
            self._held.add(future)

        def pass_on_a_cancel(settled: Future[JobOutcome]) -> None:
            # The library terminates the worker running a job it is told to cancel.
            if settled.cancelled():
                job.cancel()

        future.add_done_callback(pass_on_a_cancel)
        job.add_done_callback(lambda outcome: self._take_outcome(future, outcome))
        return future

    def _take_outcome(self, future: Future[JobOutcome], job: Future[JobOutcome]) -> None:
        """Settle ``future`` with the library's outcome of its job, unless the pool's end settled it already."""
        with self._lock:
            if future not in self._held:
                return
            self._held.discard(future)
        # The library's job is cancelled only through the cancel of ``future``, which then stays cancelled.
        if not future.set_running_or_notify_cancel():
            return
        error = job.exception()
        if error is None:
            future.set_result(job.result())
        else:
            future.set_exception(error)


def _fail(future: Future[JobOutcome], error: ComputePoolUnavailableError) -> None:
    """Fail ``future``, which its settler took from the held set, unless its caller cancelled it first."""
    if future.set_running_or_notify_cancel():
        future.set_exception(error)


def _terminate_on_sigterm() -> None:
    """Let ``SIGTERM`` end the worker process at once, whatever it runs.

    The library's own ``SIGTERM`` handler is a Python handler, which runs only between bytecodes:
    a job inside a C call would hold it off until the library's kill grace runs out. The cleanup
    the library's handler runs (``multiprocessing``'s exit function) concerns ``multiprocessing``
    children, which a worker has none of; a job's own resources are the job author's.
    """
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
