"""The parts of one moment, as the time tools reply them."""

from __future__ import annotations

from datetime import datetime
from typing import Any


def moment_parts(moment: datetime) -> dict[str, Any]:
    """The aware ``moment`` as ISO text, timestamp, date, time, weekday and broken-down parts, on its own clock."""
    return {
        "iso": moment.isoformat(),
        "timestamp_ms": int(moment.timestamp() * 1000),
        "date": moment.strftime("%Y-%m-%d"),
        "time": moment.strftime("%H:%M:%S"),
        "weekday": moment.strftime("%A"),
        "year": moment.year,
        "month": moment.month,
        "day": moment.day,
        "hour": moment.hour,
        "minute": moment.minute,
        "second": moment.second,
        "microsecond": moment.microsecond,
    }


def zoned_parts(moment: datetime) -> dict[str, Any]:
    """The parts of the aware ``moment`` with the name of its zone and its offset from UTC."""
    return {
        **moment_parts(moment),
        "timezone_name": str(moment.tzinfo),
        "utc_offset": moment.strftime("%z"),
    }
