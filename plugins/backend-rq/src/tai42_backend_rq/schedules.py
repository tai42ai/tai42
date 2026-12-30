"""Writing a typed cadence into RQ: the scheduler factory and the one schedule writer.

The factory builds the scheduler every schedule fires through
(:class:`~tai42_backend_rq.fire_scheduler.FireScheduler`).

``queue_schedule_entry`` is the one writer the create, import and update paths share, so every
schedule lands the same way, mirroring the interval seconds or cron string into the job ``meta``
for read-back. ``schedule_entry_for`` builds its entry and is the one place a cadence RQ cannot
represent is refused, before anything is written.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from tai42_contract.backend import CrontabCadence, IntervalCadence

from tai42_backend_rq.cron_time import next_cron_time
from tai42_backend_rq.fire_scheduler import FireScheduler
from tai42_backend_rq.queue import TaskBudgetQueue
from tai42_backend_rq.settings import rq_settings


def scheduler_for(connection: Any) -> FireScheduler:
    """The scheduler over the configured queue, moving each fire onto a :class:`TaskBudgetQueue`."""
    return FireScheduler(queue_name=rq_settings().queue_name, connection=connection, queue_class=TaskBudgetQueue)


def interval_seconds(cadence: IntervalCadence) -> int:
    """The whole-second interval of an interval cadence.

    The RQ scheduler re-arms an interval as ``int(interval)`` seconds, so a fractional or
    sub-second value is rejected loudly rather than silently truncated.
    """
    every = cadence.every
    seconds = int(every)
    if seconds != every or seconds < 1:
        raise ValueError(
            f"The RQ scheduler recurs on whole seconds (>= 1); interval 'every'={every!r} cannot be represented"
        )
    return seconds


@dataclass(frozen=True)
class ScheduleEntry:
    """The scheduler entry of a typed cadence: its first run, interval (``None`` for a crontab) and job meta."""

    first_run: datetime
    interval: int | None
    meta: dict[str, Any]


def schedule_entry_for(
    cadence: IntervalCadence | CrontabCadence,
    *,
    extra_meta: dict[str, Any] | None = None,
    first_run_at: datetime | None = None,
) -> ScheduleEntry:
    """The scheduler entry of a typed cadence; a cadence RQ cannot represent raises here, before any write.

    The interval seconds (whole seconds) or the cron string is mirrored into the job ``meta`` for
    read-back, beside ``extra_meta``. ``first_run_at``, when given, is the job's first run.

    Without ``first_run_at``, an interval schedule's FIRST run is one interval out, not at
    creation: an interval fires on its cadence, never the instant it is registered. Firing at
    creation would enqueue-and-reschedule the job immediately, and that reschedule
    (its zset re-add) races a delete issued right after creation, resurrecting a
    schedule the caller just removed. Deferring the first run by one interval
    means a freshly registered schedule holds a stable, unfired zset entry that a
    delete removes cleanly. A crontab schedule runs first at its next matching time
    after creation (:func:`~tai42_backend_rq.cron_time.next_cron_time`, which its every
    re-arm calls too), so it never fires at creation.
    """
    meta_data: dict[str, Any] = dict(extra_meta or {})
    now = datetime.now(UTC)

    if isinstance(cadence, IntervalCadence):
        if cadence.relative:
            raise ValueError(
                "relative interval schedules (relative=True) are not supported: "
                "the RQ scheduler re-arms an interval on its own clock"
            )
        interval = interval_seconds(cadence)
        meta_data["interval"] = interval
        return ScheduleEntry(first_run_at or now + timedelta(seconds=interval), interval, meta_data)
    cron = cadence.expression
    meta_data["cron_string"] = cron
    # Matched even under ``first_run_at``: a cron string that is invalid or matches no time raises here.
    next_match = datetime.fromtimestamp(next_cron_time(cron, now.timestamp()), UTC)
    return ScheduleEntry(first_run_at or next_match, None, meta_data)


def queue_schedule_entry(
    pipe: Any,
    entry: ScheduleEntry,
    func: Any,
    args: list[Any],
    kwargs: dict[str, Any],
    schedule_name: str,
    *,
    description: str,
) -> None:
    """Queue on ``pipe``, a transaction, the scheduled job named ``schedule_name`` from ``entry``, created or replaced.

    In one transaction, so the beat never finds a new definition at the old one's next run. ``description``
    is the text RQ shows of the job's call, and of each fire's.
    """
    scheduler = scheduler_for(pipe)
    # A fire watches the zset, and Redis counts a write of an unchanged score as no change.
    scheduler.cancel(schedule_name)
    scheduler.schedule(
        scheduled_time=entry.first_run,
        func=func,
        args=args,
        kwargs=kwargs,
        interval=entry.interval,
        result_ttl=-1,
        id=schedule_name,
        description=description,
        meta=entry.meta,
    )


async def apply_normalized_schedule(
    connection: Any,
    cadence: IntervalCadence | CrontabCadence,
    func: Any,
    args: list[Any],
    kwargs: dict[str, Any],
    schedule_name: str,
    *,
    description: str,
    extra_meta: dict[str, Any] | None = None,
    first_run_at: datetime | None = None,
) -> None:
    """Create or replace the scheduled job named ``schedule_name`` from a typed cadence (:func:`schedule_entry_for`).

    The scheduler call is blocking, so it runs off the event loop.
    """
    entry = schedule_entry_for(cadence, extra_meta=extra_meta, first_run_at=first_run_at)

    def _write() -> None:
        with connection.pipeline() as pipe:
            queue_schedule_entry(pipe, entry, func, args, kwargs, schedule_name, description=description)
            pipe.execute()

    await asyncio.to_thread(_write)
