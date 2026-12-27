"""The one spelling of a form's times: an hour of two digits, and an instant with its offset."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from tai42_kit.interactions.form_vocabulary import TYPED_TIME_PATTERN

_TYPED_TIME = re.compile(TYPED_TIME_PATTERN)
_CLOCK_DATE_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2})?")


def written_time(value: str) -> str:
    """A time typed with a one-digit hour (``9:30``) with two; any other value as it is."""
    return f"0{value}" if _TYPED_TIME.fullmatch(value) and value[1] == ":" else value


def written_date_time(value: str, time_zone: str | None) -> str:
    """A date and time without an offset (``YYYY-MM-DDTHH:MM[:SS]``) as the clock time of ``time_zone``, offset written.

    A value that carries an offset, names no real calendar time or comes with no ``time_zone`` is
    returned as it is.
    """
    if time_zone is None or not _CLOCK_DATE_TIME.fullmatch(value):
        return value
    try:
        clock = datetime.fromisoformat(value)
    except ValueError:
        return value
    return clock.replace(tzinfo=ZoneInfo(time_zone)).isoformat()


def with_times_written(schema: Any, values: Mapping[str, Any], time_zone: str | None) -> dict[str, Any]:
    """The ``values`` of ``schema``'s fields, each time and each date and time in its one spelling.

    A date and time without an offset is the clock time of ``time_zone``; where the question names no
    zone it stays as it is, for the format check to refuse.
    """
    written = dict(values)
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        return written
    for name, value in values.items():
        prop = properties.get(name)
        if not isinstance(prop, dict) or not isinstance(value, str):
            continue
        if prop.get("format") == "time":
            written[name] = written_time(value)
        elif prop.get("format") == "date-time":
            written[name] = written_date_time(value, time_zone)
    return written
