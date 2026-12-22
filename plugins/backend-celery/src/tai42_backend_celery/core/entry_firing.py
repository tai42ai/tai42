"""When the beat fires a schedule's entry: at the next run set for it, else on its cadence, and never while paused.

An entry's hash holds in its ``meta`` field what decides its next run: ``last_run_at``, which the
cadence counts from, and ``next_run_at``, a next run set by hand, a POSIX timestamp. The score of its
schedule zset member only selects the entries the beat loads. RedBeat rewrites ``meta`` at each fire
without ``next_run_at``, so a set next run is met once.
"""

from __future__ import annotations

from datetime import MINYEAR, datetime
from typing import Any

from redbeat import RedBeatScheduler, RedBeatSchedulerEntry


class ScheduledEntry(RedBeatSchedulerEntry):
    """RedBeat's entry, due at the next run set for it when it has one."""

    def __init__(self, *args: Any, next_run_at: float | None = None, **kwargs: Any) -> None:
        """Build RedBeat's entry, ``next_run_at`` the ``meta`` field of that name as RedBeat's load passes it."""
        super().__init__(*args, **kwargs)
        self.next_run_at = next_run_at

    def is_due(self) -> tuple[bool, float]:
        """Whether the entry's next run has come, paused or not, and the seconds until the run after it.

        For a run still to come, the seconds are those until it.
        """
        if self.next_run_at is None:
            return self.schedule.is_due(self.last_run_at or datetime(MINYEAR, 1, 2, tzinfo=self.schedule.tz))
        now = self._default_now()
        wait = self.next_run_at - now.timestamp()
        if wait > 0:
            return False, wait
        return True, self.schedule.is_due(now)[1]


class EntryFiringScheduler(RedBeatScheduler):
    """RedBeat's scheduler over :class:`ScheduledEntry`, passing over the runs of a paused entry."""

    Entry = ScheduledEntry

    def maybe_due(self, entry: ScheduledEntry, **kwargs: Any) -> float:
        """Send ``entry`` when it is due; a paused one that is due is moved to its next run, unsent."""
        if entry.enabled:
            return super().maybe_due(entry, **kwargs)
        is_due, wait = entry.is_due()
        if is_due:
            entry._next_instance(only_update_last_run_at=True)
        return wait
