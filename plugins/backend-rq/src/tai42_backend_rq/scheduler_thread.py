"""rq's scheduler as a thread of the worker process.

rq's ``RQScheduler`` moves ``enqueue_at`` / ``enqueue_in`` jobs out of the scheduled-job registry; rq
forks it as a child process. The worker process runs more threads than rq's loop: the host's event
loop and the threads that serve it. A child forked while one of them holds a lock inherits that lock
held with no owner to release it, and blocks on it for ever; rq's stop only sets a flag such a child
never reads, then joins it without a limit, so the worker's drain would never end. In a process
``gevent.monkey.patch_all`` has patched, where the worker loop is a greenlet on the host loop's OS
thread, a fork would also copy the hub, the host loop's tasks and its sockets into the child, which
then runs them. This scheduler runs in the worker process instead: a ``threading.Thread`` (a greenlet
under the patch) that keeps the Redis client it built in this process, is supervised by rq's own
``is_alive()`` check and is stopped by flag and join. The recurring-schedule runtime (``tai backend
beat``, the rq-scheduler package) is a different program.
"""

from __future__ import annotations

import threading
import time
from typing import override

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from rq.scheduler import RQScheduler, run


class ThreadedScheduler(RQScheduler):
    """rq's scheduler, its loop run on a daemon thread of this process rather than a forked child.

    The thread keeps rq's ``_process`` name, so rq's supervision works unchanged: the worker's
    maintenance pass restarts a thread that has died (``acquire_locks(auto_start=True)`` calls
    :meth:`start`), and rq's ``run`` logs the loop's start, its stop and any exception it raises.
    A lost Redis connection does not end the thread (:meth:`work`).
    """

    @override
    def _install_signal_handlers(self) -> None:
        """The worker process owns its signals; the stop arrives through :meth:`request_stop`."""

    @override
    def work(self) -> None:
        """Run rq's scheduler loop until it is stopped, again after each Redis connection error, which is logged.

        An error met once a stop is asked is raised.
        """
        while True:
            try:
                super().work()
            except (RedisConnectionError, RedisTimeoutError) as error:
                if self._stop_requested:
                    raise
                self.log.warning(
                    "Scheduler for %s lost Redis: %s; trying again in %s seconds",
                    ", ".join(self._queue_names),
                    error,
                    self.interval,
                )
                time.sleep(self.interval)
            else:
                return

    def start(self) -> threading.Thread:  # pyright: ignore[reportIncompatibleMethodOverride] - the thread it runs on, no fork
        """Run the scheduler loop on a daemon thread of this process, keeping the connection already built.

        rq drops the connection before it forks because a client cannot cross the fork; here the
        loop runs in this process, so it keeps the client. The thread is a daemon so a loop stuck in
        Redis I/O cannot hold the process open past the worker's end; the worker's normal end is a
        joined stop (the worker's ``stop_scheduler``).
        """
        self._status = self.Status.STARTED
        self._process = threading.Thread(target=run, args=(self,), name="Scheduler", daemon=True)
        self._process.start()
        return self._process
