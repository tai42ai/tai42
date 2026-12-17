"""The next run of a cron string, on the host's local clock: a schedule's first run and every re-arm."""

from __future__ import annotations

from datetime import datetime

from croniter import croniter
from dateutil.tz import tzlocal


def next_cron_time(cron_string: str, after: float) -> float:
    """The timestamp of ``cron_string``'s first match on the host's local clock strictly after ``after``.

    A wall time the clock shows twice (a fall-back hour) matches at each showing; one the clock skips (a
    spring-forward hour) matches at the first instant after the jump. A cron string that matches no time
    raises.
    """
    return croniter(cron_string, datetime.fromtimestamp(after, tzlocal())).get_next(float)
