"""The :class:`RqBackend` — RQ's binding of the shared launch lifecycle.

Registered on import via ``tai42_app.backends.register_backend``. It declares
three runtimes (``worker`` / ``beat`` / ``dashboard``) and nothing else:
subcommand dispatch, boot-readiness gating, off-loop running, composed
warm/cold shutdown wiring and drain-on-cancellation all come from
:class:`~tai42_kit.backend.ManagedBackend`, whose ``launch`` is the sole
:class:`~tai42_contract.backend.Backend` method and is never overridden here.
``worker`` and ``beat`` run on the host's thread; ``dashboard`` blocks the loop.
"""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, ClassVar, Self

from redis import Redis
from rq_scheduler.utils import setup_loghandlers
from tai42_contract.app import tai42_app
from tai42_contract.backend.runtime import BackendRuntime, ExecutionMode, HttpLiveness, ProgressLiveness
from tai42_kit.backend import ManagedBackend

from tai42_backend_rq import beat
from tai42_backend_rq.queue import TaskBudgetQueue
from tai42_backend_rq.settings import RqSettings, rq_settings
from tai42_backend_rq.worker import RqWorkerRuntime, rq_redis_connection


class _InlineRuntime(BackendRuntime):
    """A runtime run INLINE on the serving loop, from its raw subcommand args.

    The dashboard runs rq-dashboard's command whole on the serving loop: this
    process is no fleet member — no census row, no reload or recycle — and stops
    as the command stops on the process's signals.
    """

    mode = ExecutionMode.inline

    def __init__(self, args: Sequence[str]) -> None:
        self._args = list(args)

    @classmethod
    def from_args(cls, args: Sequence[str]) -> Self:
        return cls(args)


class _VendorCliRuntime(_InlineRuntime):
    """A vendor CLI entrypoint whose options belong to the vendor, handed through as argv."""

    argv0: ClassVar[str]
    """The program name the vendor CLI expects to find in ``sys.argv[0]``."""

    def _publish_argv(self) -> None:
        """Hand this runtime's options to the vendor CLI the only way it reads them — the process argv."""
        sys.argv = [self.argv0, *self._args]


class RqBeatRuntime(BackendRuntime):
    """The rq beat: moves due scheduled jobs onto the queue, on the host's thread.

    It enqueues work rather than pulling it, so it is not a consuming runtime. Its options are
    those of :data:`~tai42_backend_rq.beat.beat_command`, and each pass of the scheduler's loop
    reports this process's progress. The run holds the scheduler the build made, and so the
    scheduler class, the queue class and the connection of the beat module this build saw,
    whatever a later config reload re-imports.
    """

    name = "beat"
    mode = ExecutionMode.worker_thread
    liveness = ProgressLiveness()

    def __init__(self, options: Mapping[str, Any]) -> None:
        """Hold the parsed ``options`` and the stop the scheduler's loop reads."""
        self._options = options
        self._stop = threading.Event()
        self._connection: Redis | None = None
        self._scheduler: beat.HostedScheduler | None = None

    @classmethod
    def from_args(cls, args: Sequence[str]) -> Self:
        """Parse the beat's options strictly: an unknown one raises :class:`click.UsageError`."""
        with beat.beat_command.make_context("rq-scheduler", list(args)) as context:
            return cls(context.params)

    async def build(self) -> None:
        """Apply ``--path`` and ``--pid``, then build the scheduler on a connection made by the kit seam."""
        options = self._options
        if options["path"]:
            sys.path = options["path"].split(":") + sys.path
        if options["pid"]:
            Path(options["pid"]).write_text(str(os.getpid()))
        self._connection = rq_redis_connection(options["url"])
        self._scheduler = beat.HostedScheduler(
            connection=self._connection,
            interval=options["interval"],
            job_class=options["job_class"],
            queue_class=TaskBudgetQueue,
            report_progress=self.report_progress,
            stop=self._stop,
        )

    def run_blocking(self) -> None:
        """Run the scheduler's loop until it is asked to stop, or for one pass with ``--burst``."""
        if self._scheduler is None:
            raise RuntimeError("rq beat runtime was driven before build() constructed the scheduler")
        options = self._options
        setup_loghandlers("DEBUG" if options["verbose"] else "WARNING" if options["quiet"] else "INFO")
        try:
            self._scheduler.run(burst=options["burst"])
        except beat.BeatStopped:
            return

    def request_drain(self) -> None:
        """End the scheduler's loop at its next pass."""
        self._stop.set()

    @property
    def drain_window(self) -> float:
        """The sleep between two passes, ``--interval``: the loop reads the stop at the top of each."""
        return float(self._options["interval"])

    async def aclose(self) -> None:
        """Close the scheduler's connection."""
        if self._connection is not None:
            self._connection.close()


class RqDashboardRuntime(_VendorCliRuntime):
    """``rq-dashboard``: the web view over the queues, which also requeues, deletes and empties jobs and queues.

    An orchestrator probes it over HTTP on ``/favicon.ico``, which the dashboard serves from
    its own package without reading Redis, so a store outage does not restart a healthy
    server. With ``--username`` set, every route asks for basic auth, this one included.
    """

    name = "dashboard"
    liveness = HttpLiveness("/favicon.ico")
    argv0 = "rq-dashboard"

    def run_blocking(self) -> None:
        """Run the ``rq-dashboard`` web view in the foreground."""
        self._publish_argv()
        # Imported on the path that runs it: the dashboard drags in a whole web
        # stack that a worker or beat process must never pay for.
        from rq_dashboard.cli import run as dashboard_main

        dashboard_main()


class RqBackend(ManagedBackend):
    """RQ execution backend: ``launch`` runs worker/beat/dashboard."""

    label = "rq"
    runtimes: ClassVar[Mapping[str, type[BackendRuntime]]] = {
        "worker": RqWorkerRuntime,
        "beat": RqBeatRuntime,
        "dashboard": RqDashboardRuntime,
    }

    @property
    def dispatch_settings(self) -> RqSettings:
        """The ``RQ_`` env group, read live."""
        return rq_settings()


# Plain call (not decorator) so ``RqBackend`` keeps its concrete class type.
tai42_app.backends.register_backend(RqBackend)
