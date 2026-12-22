"""The scheduler every schedule fires through: each fire of a schedule is a job of its own.

A schedule is the scheduled job whose id is its name (:mod:`tai42_backend_rq.schedule_store`); it stays
in the scheduler's zset for its next run and is never itself queued. Each fire is a new job, its id the
schedule's name, ``-fire-`` and a fresh hex, carrying the schedule's function and arguments, so a fire
run again (rq's requeue of its failed job) runs under the same id while the next fire runs under
another: the id is the fire's identity, which keys the input a fire at a session or an agent delivers.
The id of a schedule's latest fire is kept on the schedule's job hash (:func:`latest_fire_id`).

A due fire is queued and the schedule re-armed on the schedule as it stands, not as the beat loaded it: an
act on the schedule that lands before the fire's transaction wins.
"""

from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime
from typing import Any

from rq.exceptions import NoSuchJobError
from rq_scheduler import Scheduler

from tai42_backend_rq.cron_time import next_cron_time
from tai42_backend_rq.settings import rq_settings

#: The schedule's job-hash field holding the id of its latest fire.
_LATEST_FIRE_FIELD = "latest_fire"


class FireScheduler(Scheduler):
    """rq-scheduler's scheduler, queueing each fire of a schedule as a job of its own."""

    def enqueue_job(self, job: Any) -> None:
        """Queue the due fire of the schedule ``job`` names and re-arm it for its next run, in one transaction.

        The transaction watches the scheduler's zset, which every act on a schedule's run writes, and is decided
        again when the zset changed under it. A schedule no longer stored, or whose next run is no longer due,
        is left as it is.
        """

        def claim(pipe: Any) -> None:
            due_at = pipe.zscore(self.scheduled_jobs_key, job.id)
            now = datetime.now(UTC).timestamp()
            if due_at is None or due_at > now:
                return
            try:
                schedule = self.job_class.fetch(job.id, connection=self.connection)
            except NoSuchJobError:
                return
            next_run = _next_run_after(schedule, now)
            pipe.multi()
            self._queue_fire(schedule, kept_seconds=next_run - now, pipe=pipe)
            pipe.zadd(self.scheduled_jobs_key, {schedule.id: next_run})

        self.connection.transaction(claim, self.scheduled_jobs_key)

    def run_by_hand(self, job: Any) -> None:
        """Queue a fire of the schedule ``job`` now, its next run left as it is."""
        now = datetime.now(UTC).timestamp()
        with self.connection.pipeline() as pipe:
            self._queue_fire(job, kept_seconds=_next_run_after(job, now) - now, pipe=pipe)
            pipe.execute()

    def _queue_fire(self, job: Any, *, kept_seconds: float, pipe: Any) -> None:
        """Queue on ``pipe`` a new job for one fire of the schedule ``job``, marked as the schedule's latest fire.

        The fire keeps the schedule's timeout and time to live and takes the worker's result time to live,
        not the schedule's, which keeps its job for every run; a failed fire is kept, with its result, for
        ``kept_seconds``.
        """
        queue = self.get_queue_for_job(job)
        fire = queue.create_job(
            job.func_name,
            args=job.args,
            kwargs=job.kwargs,
            timeout=job.timeout,
            ttl=job.ttl,
            failure_ttl=math.ceil(kept_seconds),
            description=job.description,
            job_id=f"{job.id}-fire-{uuid.uuid4().hex}",
        )
        queue.enqueue_job(fire, pipeline=pipe, at_front=bool(job.enqueue_at_front))
        pipe.hset(rq_settings().rq_job_key(job.id), _LATEST_FIRE_FIELD, fire.id)


def _next_run_after(job: Any, now: float) -> float:
    """The next run of the schedule ``job`` on its cadence, counted from ``now``.

    An interval is that many seconds on, a cron string its next match in UTC (:func:`next_cron_time`); a
    job whose meta holds neither raises.
    """
    interval = job.meta.get("interval")
    if interval:
        return now + int(interval)
    cron_string = job.meta.get("cron_string")
    if cron_string:
        return next_cron_time(cron_string, now)
    raise ValueError(f"scheduled job {job.id!r} has no 'interval' or 'cron_string' in its meta")


def latest_fire_id(connection: Any, schedule: str) -> str | None:
    """The id of ``schedule``'s latest fire's job, ``None`` before its first fire."""
    raw = connection.hget(rq_settings().rq_job_key(schedule), _LATEST_FIRE_FIELD)
    if isinstance(raw, bytes):
        return raw.decode()
    return raw
