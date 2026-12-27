"""When the beat fires a schedule's entry: at the next run set for it, else on its cadence, and never while paused.

An entry's hash holds in its ``meta`` field what decides its next run: ``last_run_at``, which the
cadence counts from, and ``next_run_at``, a next run set by hand, a POSIX timestamp. The score of its
schedule zset member only selects the entries the beat loads. :func:`queue_run_state` is the one
writer of the two, in one transaction.

The beat loads every entry it selects, then fires them one by one, and an act on a schedule may land
in between. So a fire is decided and re-armed on the entry as it stands, in one transaction watching
the entry's hash: an act that lands before that transaction wins, and one after it finds the entry
re-armed. A fire writes ``meta`` without ``next_run_at``, so a set next run is met once.

A fire whose send fails is put back: the entry gets the run state it had before the fire, so the run
is still due and each later tick tries it again, and its ``fire_error`` field says why until a send
succeeds. An act that landed since the fire wins there too: the entry is then left as the act set it.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import MINYEAR, datetime
from typing import Any, cast

from celery import Celery
from celery.beat import SchedulingError
from celery.schedules import BaseSchedule, crontab
from redbeat import RedBeatScheduler, RedBeatSchedulerEntry
from redbeat.decoder import RedBeatJSONEncoder
from redbeat.schedulers import get_redis
from tai42_contract.backend import ScheduleRowError
from tai42_kit.backend import derived_queue

from tai42_backend_celery.core.settings import celery_settings

logger = logging.getLogger(__name__)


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


@dataclass(frozen=True)
class _Fire:
    """A claimed fire: the entry to send, what the claim wrote, and what stood on the entry before it."""

    entry: ScheduledEntry
    wait: float
    written: Mapping[str, Any]
    meta: Mapping[str, Any]
    score: float
    error: str | None


class EntryFiringScheduler(RedBeatScheduler):
    """RedBeat's scheduler over :class:`ScheduledEntry`, claiming each fire on the entry as it stands."""

    Entry = ScheduledEntry

    def __init__(self, app: Celery, **kwargs: Any) -> None:
        """Build RedBeat's scheduler, with the store's name of the entry-hash field that holds a fire's error."""
        # The store imports this module, so its name can be read only once both are loaded.
        from tai42_backend_celery.core.schedule_store import _FIRE_ERROR_FIELD

        self._fire_error_field = _FIRE_ERROR_FIELD
        super().__init__(app, **kwargs)

    def maybe_due(self, entry: ScheduledEntry, **kwargs: Any) -> float:
        """Send the schedule ``entry`` names when it is due as stored now, its next run written first.

        It is sent to the queue the settings name when it is sent.
        A paused one that is due is moved to its next run, unsent. One no longer stored sends and writes
        nothing. A send that fails is logged and put back (:meth:`_put_back`); one that succeeds removes
        the error the entry held. Returns the seconds until its next run, or the longest the beat sleeps
        for one gone.
        """
        claimed = self._claim(entry.key)
        if not isinstance(claimed, _Fire):
            return claimed
        options = cast(dict[str, Any], claimed.entry.options)
        claimed.entry.options = {**options, "queue": derived_queue(celery_settings().queue_name, None)}
        logger.info("Scheduler: Sending due task %s (%s)", claimed.entry.name, claimed.entry.task)
        try:
            self.apply_async(claimed.entry, advance=False, **kwargs)
        except SchedulingError as failure:
            logger.exception("Scheduler: the run of %s stays due: its send failed", claimed.entry.name)
            self._put_back(claimed, failure)
        else:
            if claimed.error is not None:
                self._remove_error(claimed.entry.key, claimed.error)
        return claimed.wait

    def _claim(self, key: str) -> _Fire | float:
        """Write the next run of the entry ``key`` if it is due, and return its fire, or the seconds to wait for none.

        A claim whose reply was lost is run again and finds its own write: that run is still sent.
        """
        fire: _Fire | None = None

        def claim(pipe: Any) -> _Fire | float:
            nonlocal fire
            try:
                stored = self.Entry.from_key(key, app=self.app)
            except KeyError:
                return self.max_interval
            if fire is not None and stored.last_run_at == fire.written["last_run_at"]:
                return fire
            is_due, wait = stored.is_due()
            if not is_due:
                return wait
            schedule_key = self.app.redbeat_conf.schedule_key
            stored_meta, error = pipe.hmget(key, "meta", self._fire_error_field)
            stored_score = pipe.zscore(schedule_key, key)
            runs = stored.total_run_count + (1 if stored.enabled else 0)
            meta, score = cadence_from_now(self.app, stored.schedule, {"total_run_count": runs})
            pipe.multi()
            queue_run_state(pipe, schedule_key, key, meta, score)
            before = self.Entry.decode_meta(stored_meta)
            fire = _Fire(stored, wait, meta, before, stored_score, error) if stored.enabled else None
            return wait if fire is None else fire

        return get_redis(self.app).transaction(claim, key, value_from_callable=True)

    def _put_back(self, fire: _Fire, failure: SchedulingError) -> None:
        """Make the run of ``fire`` due again and record ``failure`` as the entry's error.

        Nothing is written on an entry that an act changed or removed since the claim.
        """
        key = fire.entry.key
        error = ScheduleRowError(message=str(failure), at_iso=self.app.now().isoformat())

        def put_back(pipe: Any) -> None:
            if self.Entry.decode_meta(pipe.hget(key, "meta")) != fire.written:
                return
            pipe.multi()
            queue_run_state(pipe, self.app.redbeat_conf.schedule_key, key, fire.meta, int(fire.score))
            pipe.hset(key, self._fire_error_field, error.model_dump_json())

        get_redis(self.app).transaction(put_back, key)

    def _remove_error(self, key: str, error: str) -> None:
        """Remove ``error`` from the entry ``key``, unless the sent job has recorded one of its own by now."""

        def remove(pipe: Any) -> None:
            if pipe.hget(key, self._fire_error_field) != error:
                return
            pipe.multi()
            pipe.hdel(key, self._fire_error_field)

        get_redis(self.app).transaction(remove, key)
