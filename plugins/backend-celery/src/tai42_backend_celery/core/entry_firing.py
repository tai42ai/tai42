"""When the beat fires a schedule's entry: at the next run set for it, else on its cadence, and never while paused.

An entry's hash holds in its ``meta`` field what decides its next run: ``last_run_at``, which the
cadence counts from, and ``next_run_at``, a next run set by hand, a POSIX timestamp. The score of its
schedule zset member only selects the entries the beat loads. :func:`queue_run_state` is the one
writer of the two, in one transaction.

The beat loads every entry it selects, then fires them one by one, and an act on a schedule may land
in between. So a fire is decided and re-armed on the entry as it stands, in one transaction watching
the entry's hash: an act that lands before that transaction wins, and one after it finds the entry
re-armed. A fire writes ``meta`` without ``next_run_at``, so a set next run is met once.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import MINYEAR, datetime
from typing import Any, cast

from celery import Celery
from celery.schedules import BaseSchedule, crontab
from redbeat import RedBeatScheduler, RedBeatSchedulerEntry
from redbeat.decoder import RedBeatJSONEncoder
from redbeat.schedulers import get_redis


class ScheduledEntry(RedBeatSchedulerEntry):
    """RedBeat's entry, due at the next run set for it when it has one."""

    name: str
    schedule: BaseSchedule

    def __init__(self, *args: Any, next_run_at: float | None = None, **kwargs: Any) -> None:
        """Build RedBeat's entry, ``next_run_at`` the ``meta`` field of that name as RedBeat's load passes it."""
        super().__init__(*args, **kwargs)
        self.next_run_at = next_run_at

    @classmethod
    def from_stored(cls, app: Celery, definition: str, meta: str | None) -> ScheduledEntry:
        """The entry of a stored hash's ``definition`` and ``meta`` fields."""
        run_state = cls.decode_meta(meta)
        entry = cls(app=app, **{**cls.decode_definition(definition), **run_state})
        # Celery's constructor takes an absent last run as now.
        entry.last_run_at = run_state["last_run_at"]
        return entry

    @property
    def due_at(self) -> datetime | None:
        """The cadence's next time after the last run: a crontab's is its match itself, to the second.

        RedBeat adds the wait read from a later clock to the last run, which lands just before the match.
        """
        if self.last_run_at is None or not isinstance(self.schedule, crontab):
            return super().due_at
        start, until_match, _ = self.schedule.remaining_delta(self.last_run_at)
        return start + until_match

    def is_due(self) -> tuple[bool, float]:
        """Whether the entry's next run has come, paused or not, and the seconds until the run after it.

        For a run still to come, the seconds are those until it.
        """
        if self.next_run_at is None:
            return self._cadence_due(self.last_run_at or datetime(MINYEAR, 1, 2, tzinfo=self.schedule.tz))
        now = self._default_now()
        wait = self.next_run_at - now.timestamp()
        if wait > 0:
            return False, wait
        return True, self._cadence_due(now)[1]

    def _cadence_due(self, last_run_at: datetime) -> tuple[bool, float]:
        """Whether the cadence's time after ``last_run_at`` has come, and the seconds until the next one.

        Celery annotates those seconds as a ``datetime``.
        """
        return cast("tuple[bool, float]", self.schedule.is_due(last_run_at))


def cadence_from_now(app: Celery, cadence: BaseSchedule, meta: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
    """``meta`` with the last run now and no set next run, and the score of ``cadence``'s next time from now."""
    started = ScheduledEntry(schedule=cadence, app=app)
    kept = {field: value for field, value in meta.items() if field != "next_run_at"}
    return {**kept, "last_run_at": started.last_run_at}, started.score


def queue_run_state(pipe: Any, schedule_key: str, key: str, meta: Mapping[str, Any], score: int) -> None:
    """Queue the ``meta`` of the entry ``key`` and its score in the schedule zset on ``pipe``, a transaction."""
    pipe.hset(key, "meta", json.dumps(meta, cls=RedBeatJSONEncoder))
    pipe.zadd(schedule_key, {key: score})


class EntryFiringScheduler(RedBeatScheduler):
    """RedBeat's scheduler over :class:`ScheduledEntry`, claiming each fire on the entry as it stands."""

    Entry = ScheduledEntry

    def maybe_due(self, entry: ScheduledEntry, **kwargs: Any) -> float:
        """Send the schedule ``entry`` names when it is due as stored now, its next run written first.

        A paused one that is due is moved to its next run, unsent. One no longer stored sends and writes
        nothing. A claim whose reply was lost is run again and finds its own write: that run is still sent.
        Returns the seconds until its next run, or the longest the beat sleeps for one gone.
        """
        written: tuple[datetime, tuple[ScheduledEntry, bool, float]] | None = None

        def claim(pipe: Any) -> tuple[ScheduledEntry, bool, float] | None:
            nonlocal written
            try:
                stored = self.Entry.from_key(entry.key, app=self.app)
            except KeyError:
                return None
            if written is not None and stored.last_run_at == written[0]:
                return written[1]
            is_due, wait = stored.is_due()
            if is_due:
                runs = stored.total_run_count + (1 if stored.enabled else 0)
                meta, score = cadence_from_now(self.app, stored.schedule, {"total_run_count": runs})
                pipe.multi()
                queue_run_state(pipe, self.app.redbeat_conf.schedule_key, entry.key, meta, score)
                written = meta["last_run_at"], (stored, is_due, wait)
            return stored, is_due, wait

        claimed = get_redis(self.app).transaction(claim, entry.key, value_from_callable=True)
        if claimed is None:
            return self.max_interval
        stored, is_due, wait = claimed
        if is_due and stored.enabled:
            return super().maybe_due(stored, advance=False, **kwargs)
        return wait
