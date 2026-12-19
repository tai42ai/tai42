"""The next run of a cron string, matched in UTC: a schedule's first run and every re-arm."""

from __future__ import annotations

from datetime import UTC, datetime

from croniter import croniter


def next_cron_time(cron_string: str, after: float) -> float:
    """The timestamp of ``cron_string``'s first match in UTC strictly after ``after``, whatever the host's zone.

    A cron string that matches no time raises.
    """
    return croniter(cron_string, datetime.fromtimestamp(after, UTC)).get_next(float)
