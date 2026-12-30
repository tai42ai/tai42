"""The event loops a task's jobs run their async work on.

asyncio runs one loop per OS thread at a time, so how a job reaches a loop follows how the pool
runs its jobs. A pool that gives every running job an OS thread of its own (``prefork``, ``solo``,
``threads``) lets each job run a loop itself: :class:`PrivateLoops` keeps one loop per job running
at once, each a :class:`~tai42_kit.backend.private_loop.PrivateLoop` that runs job after job and
ends as the kit ends such a loop. A green pool (``gevent``, ``eventlet``) runs every job of the
worker process, whatever its task, as a green thread of the process's one OS thread, which runs one
loop: the host's, which the launch serves on. The kit's
:class:`~tai42_kit.backend.shared_loop.SharedLoop` hands each job's coroutine to that loop, and the
job's wait for its result yields to the pool, so the jobs' async work interleaves on the one loop.

A private loop whose job's work could not be ended is closed by the job and leaves the open ones as
the job gives it back; the next job makes a loop anew. Each private loop releases the kit's
loop-bound resources (pooled clients, checkpoint savers) on itself as it closes
(:meth:`PrivateLoops.close`, once the process that ran the jobs stops).

A configuration reload retires the client epoch the loops' resources were made under. A loop a job is
running closes them as the job gives it back
(:meth:`~tai42_kit.backend.private_loop.PrivateLoop.close_retired_epochs`), before it serves the next
job; a free loop, which no job may run for long, is closed whole at the reload, and the next job makes
its own. That close runs on a thread of its own: the reload advances the epoch on the thread of the
host's running loop, where no other loop can run.

The host's loop is the host's to run: an exception its run raises, and a ``SystemExit`` or
``KeyboardInterrupt`` a job's task raises there, which asyncio throws out of the loop, end the
host's run of it and with it the process, the host ending every task left on the loop, the jobs'
among them, as it leaves. The kit resources bound to the host's loop are the host's, released by
its stop.

Pure Python cannot guard every instruction against an asynchronous exception (a signal handler's,
or one a green library throws), so an exception that lands in this module's own bookkeeping is
raised where it lands: on a job's own thread the job raises it, and in ``close``, ``close`` raises
it. One that lands as a job gives its loop back leaves that loop held by no job and served to none
again; ``close`` still ends it.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Coroutine
from typing import Any

from tai42_kit.backend import PrivateLoop
from tai42_kit.clients.epoch_watch import watch_client_epoch

logger = logging.getLogger(__name__)


class PrivateLoops:
    """One loop per job running at once: the job runs it itself, and a free one serves the next job."""

    def __init__(self) -> None:
        """Start with no loop; the first job makes one."""
        self._lock = threading.Lock()
        self._free: list[PrivateLoop] = []
        self._open: list[PrivateLoop] = []
        self._closers: list[threading.Thread] = []
        watch_client_epoch(self)

    def run(self, coroutine: Coroutine[Any, Any, Any]) -> Any:
        """Run ``coroutine`` to completion as one job on a loop no other job is running, and return its result.

        The loop runs it as :meth:`~tai42_kit.backend.private_loop.PrivateLoop.run` states, and is
        free for the next job after, unless the job's work on it could not be ended and it closed.
        A job for which no loop could be taken closes ``coroutine``.
        """
        try:
            private = self._hold()
        except BaseException:
            coroutine.close()
            raise
        try:
            return private.run(coroutine)
        finally:
            self._give_back(private)

    def _hold(self) -> PrivateLoop:
        """Take a free open loop, or make one when none is."""
        with self._lock:
            private: PrivateLoop | None = None
            while private is None and self._free:
                private = self._free.pop()
                if private.closed:
                    self._open.remove(private)
                    private = None
            if private is None:
                private = PrivateLoop()
                self._open.append(private)
        return private

    def _give_back(self, private: PrivateLoop) -> None:
        """Free ``private`` for the next job, rid of what retired client epochs left on it.

        A closed one leaves the open loops instead. A failure to close what an epoch left is logged: the job
        has ended with its own outcome, and the loop serves the next one.
        """
        while True:
            # The epoch is read under the lock the loop is freed under: an advance after the read finds the
            # loop among the free ones (:meth:`epoch_retired`).
            with self._lock:
                if private not in self._open:
                    return
                if private.closed:
                    self._open.remove(private)
                    return
                if not private.holds_retired_epochs:
                    self._free.append(private)
                    return
            try:
                private.close_retired_epochs()
            except Exception:
                logger.exception("closing what a retired configuration left on a job's event loop failed")

    def epoch_retired(self) -> None:
        """Close every free loop, on a thread of its own; a loop a job runs is left to the job's end."""
        with self._lock:
            self._closers = [closer for closer in self._closers if closer.is_alive()]
            if not self._free:
                return
            closer = threading.Thread(target=_close_free, args=(self._free,), name="retired-job-loops")
            closer.start()
            self._closers.append(closer)
            self._open = [private for private in self._open if private not in self._free]
            self._free = []

    @property
    def count(self) -> int:
        """How many loops are open."""
        with self._lock:
            return len(self._open)

    def close(self) -> None:
        """Close every loop (:meth:`~tai42_kit.backend.private_loop.PrivateLoop.close`), each even when another's fails.

        The failures are then raised together. The loops a reload is closing are waited for.
        """
        with self._lock:
            loops, self._open, self._free = self._open, [], []
            closers, self._closers = self._closers, []
        failures: list[Exception] = []
        for private in loops:
            try:
                private.close()
            except Exception as failure:
                failures.append(failure)
        for closer in closers:
            closer.join()
        if failures:
            raise ExceptionGroup("closing the task's event loops failed", failures)


def _close_free(loops: list[PrivateLoop]) -> None:
    """Close each of ``loops``, which no job runs; a failure is logged, since nobody waits for the thread."""
    for private in loops:
        try:
            private.close()
        except Exception:
            logger.exception("closing a free job loop after a configuration reload failed")
