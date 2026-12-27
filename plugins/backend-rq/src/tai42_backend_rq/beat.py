"""The rq beat: rq-scheduler's run loop over the fire scheduler, on a connection built by the kit seam.

:data:`beat_command` takes the rq-scheduler options that are not about the connection, with
rq-scheduler's own names and meanings, and the URL override ``-u/--url``. With no ``--interval``
the beat looks once a second, the shortest interval a schedule is accepted with. The
connection is the one the rq worker uses (:func:`~tai42_backend_rq.worker.rq_redis_connection`),
so the URL resolves from ``RQ_REDIS_URL`` with the ``TAI_DEFAULT_REDIS_URL`` fallback, and
the ``RQ_*`` connection retry and socket timeouts reach every scheduler command. The
scheduler's loop has no reconnect of its own: a Redis error the retry does not ride out
ends the beat. Every moved job lands on the plugin's queue class, which bounds it by the
dispatch job budget, each fire of a schedule as a job of its own
(:class:`~tai42_backend_rq.fire_scheduler.FireScheduler`).

The loop runs on the host's thread (:class:`HostedScheduler`): each pass reports through the
progress reporter it is handed, and the pass after a stop request ends the loop.
"""

from __future__ import annotations

import threading
from typing import Any

import click
from tai42_contract.backend.runtime import ProgressReporter

from tai42_backend_rq.fire_scheduler import FireScheduler

# The promise of a scheduler whose interval is not positive: its loop passes without sleeping,
# so its next pass is due as soon as the current one's Redis commands return.
_SPIN_PROMISE_SECONDS = 1.0


@click.command("rq-scheduler")
@click.option("-b", "--burst", is_flag=True, default=False, help="Run in burst mode (quit after all work is done)")
@click.option("-v", "--verbose", is_flag=True, default=False, help="Show more output")
@click.option("--quiet", is_flag=True, default=False, help="Show less output")
@click.option("-u", "--url", default=None, help="Redis URL (default: the RQ_REDIS_URL setting)")
@click.option(
    "-i",
    "--interval",
    type=float,
    default=1.0,
    help="How often the scheduler checks for new jobs to add to the queue (in seconds, can be floating-point)",
)
@click.option("--path", default=".", help="Specify the import path.")
@click.option("--pid", default=None, metavar="FILE", help="A filename to use for the PID file.")
@click.option("-j", "--job-class", default=None, help="Custom RQ Job class")
def beat_command(**options: Any) -> None:
    """Run the rq scheduler: move due scheduled jobs onto their queue.

    The command is the beat's option surface: the beat runtime parses through it and never runs it.
    """


class BeatStopped(Exception):  # noqa: N818 - the asked end of the loop, not an error condition
    """The beat was asked to stop.

    rq-scheduler's run loop has no stop flag: the pass after the request leaves it through this,
    past the loop's own release of the lock and registration of its death.
    """


class HostedScheduler(FireScheduler):
    """The fire scheduler as the host's thread runs it.

    rq-scheduler's ``run`` calls ``heartbeat`` at the top of every pass, then sleeps at most its
    ``interval`` before the next one, so each heartbeat promises the next pass within that
    interval, and one that finds ``stop`` set ends the loop (:class:`BeatStopped`). A non-positive
    interval makes the loop pass without sleeping; the promise is then :data:`_SPIN_PROMISE_SECONDS`.
    """

    def __init__(
        self,
        *args: Any,
        report_progress: ProgressReporter,
        interval: float,
        stop: threading.Event,
        **kwargs: Any,
    ) -> None:
        """Build rq-scheduler's scheduler, reporting through ``report_progress`` until ``stop`` is set."""
        # rq-scheduler is untyped, so its ``interval=60`` default reads as ``int``; its own CLI
        # passes the float the ``--interval`` option parses.
        super().__init__(*args, interval=interval, **kwargs)  # pyright: ignore[reportArgumentType]
        self._report_progress = report_progress
        self._stop = stop
        self._next_pass_within = interval if interval > 0 else _SPIN_PROMISE_SECONDS

    def _install_signal_handlers(self) -> None:
        """Install none: the host owns the process's signals, and an install off the main thread raises."""

    def heartbeat(self) -> None:
        """End the loop if it was asked to stop, else report this pass and refresh rq-scheduler's registration key."""
        if self._stop.is_set():
            raise BeatStopped
        self._report_progress(next_within=self._next_pass_within)
        super().heartbeat()
