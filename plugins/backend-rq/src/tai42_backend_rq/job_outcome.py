"""A job's outcome, read through RQ's own job API, once or until a deadline.

Each read is blocking Redis work run on a thread; the wait between reads is on the event loop,
so cancelling a wait stops it before its next read.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from rq.exceptions import NoSuchJobError
from rq.job import Job, JobStatus
from tai42_contract.interactions import RunTerminalFailed
from tai42_kit.backend.job_end import revived_failure

from tai42_backend_rq.job_loop import RUN_FAILURE_META
from tai42_backend_rq.job_status import ENDED_STATUSES

#: Seconds between two reads of a job still running.
_POLL_SECONDS = 0.25

#: The failure reason of a failed job whose stored traceback is gone.
_NO_FAILURE_DETAILS = "no failure details retained"

#: How the text RQ stores for a run that was cut begins: its work-horse died, or its whole worker did.
_CUT_RUN_REASONS = ("Work-horse terminated unexpectedly;", "Moved to FailedJobRegistry, due to AbandonedJobError,")


@dataclass(frozen=True)
class JobFinished:
    """The job finished; ``value`` is its latest run's return value."""

    value: Any


@dataclass(frozen=True)
class JobResultGone:
    """The job finished, but RQ no longer retains its result."""


@dataclass(frozen=True)
class JobFailed:
    """The job failed; ``reason`` is RQ's stored traceback text, ``run_failure`` what its run failed with, if stored."""

    reason: str
    run_failure: RunTerminalFailed | None = None

    @property
    def run_was_cut(self) -> bool:
        """Whether the job's worker died inside the run."""
        return self.reason.startswith(_CUT_RUN_REASONS)

    def error(self, job: str) -> Exception:
        """The error a read of ``job``'s result raises: what its run failed with, else RQ's stored traceback text."""
        failed = RuntimeError(f"{job} failed: {self.reason}")
        if self.run_failure is None:
            return failed
        self.run_failure.__cause__ = failed
        return self.run_failure


@dataclass(frozen=True)
class JobEnded:
    """The job ended without a result (stopped or cancelled)."""

    status: JobStatus


@dataclass(frozen=True)
class JobNotFound:
    """RQ holds no job under the id."""


@dataclass(frozen=True)
class JobRunning:
    """The job had not ended when the read gave up; ``status`` is its last status."""

    status: JobStatus


JobOutcome = JobFinished | JobResultGone | JobFailed | JobEnded | JobNotFound | JobRunning


def read_job_outcome(job: Job) -> JobOutcome:
    """Read ``job`` once (blocking); a job not yet ended reads as :class:`JobRunning`."""
    try:
        job.refresh()
    except NoSuchJobError:
        return JobNotFound()
    status = job.get_status(refresh=False)
    if status == JobStatus.FINISHED:
        result = job.latest_result()
        return JobResultGone() if result is None else JobFinished(result.return_value)
    if status == JobStatus.FAILED:
        result = job.latest_result()
        end = job.meta.get(RUN_FAILURE_META)
        return JobFailed(
            result.exc_string if result is not None and result.exc_string else _NO_FAILURE_DETAILS,
            None if end is None else revived_failure(end),
        )
    if status in ENDED_STATUSES:
        return JobEnded(status)
    return JobRunning(status)


async def wait_for_job_outcome(job: Job, timeout: float | None) -> JobOutcome:
    """Re-read ``job`` until it ends or ``timeout`` seconds pass; ``None`` reads it once."""
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        outcome = await asyncio.to_thread(read_job_outcome, job)
        if not isinstance(outcome, JobRunning) or deadline is None or time.monotonic() >= deadline:
            return outcome
        await asyncio.sleep(_POLL_SECONDS)
