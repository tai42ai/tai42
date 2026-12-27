"""The observability routes' query string decoded into the contract's neutral types.

The time window (``parse_time_range``) and the metrics bucket size (``select_granularity``):
each reads a Starlette ``Request``'s query, does no I/O and raises ``RequestParseError``
(→ 400) on malformed input.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal, get_args

if TYPE_CHECKING:
    from starlette.requests import Request


class RequestParseError(Exception):
    """A query parameter is missing or malformed — the handler maps it to a loud 400.

    Distinct from a reader/backend failure, which propagates as a 500, or as one of the three typed
    monitoring errors the router maps: read-not-supported to 501, read-not-served to 400, trace-not-found
    to 404.
    """


_RELATIVE_RE = re.compile(r"^(\d+)([hdw])$")
_RELATIVE_UNIT = {"h": "hours", "d": "days", "w": "weeks"}
_DEFAULT_FROM = "30d"

# The closed value set the metrics query parser accepts, a ``Literal`` type so the door's query
# model publishes the same vocabulary the check enforces: a value outside it is a 400 and is
# absent from the emitted OpenAPI parameter's enum.

#: The bucket sizes the metrics door serves; anything else is a 400.
MetricsGranularity = Literal["hour", "day", "week"]
GRANULARITIES: tuple[MetricsGranularity, ...] = get_args(MetricsGranularity)


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _parse_instant(value: str, *, now: datetime, field: str) -> datetime:
    """Resolve an absolute ISO instant or a relative token (e.g. ``7d`` = 7 days ago), normalized to UTC."""
    match = _RELATIVE_RE.match(value)
    try:
        if match:
            amount, unit = int(match.group(1)), match.group(2)
            return now - timedelta(**{_RELATIVE_UNIT[unit]: amount})
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise RequestParseError(f"Invalid {field}: {value}") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def parse_time_range(request: Request) -> tuple[datetime, datetime]:
    r"""The ``from`` / ``to`` window: each is an ISO instant or a relative token (``\\d+[hdw]``).

    ``from`` defaults to ``30d`` ago, ``to`` to now. ``from`` at or after ``to`` is a 400.
    """
    q = request.query_params
    now = _now_utc()
    t0 = _parse_instant(q.get("from") or _DEFAULT_FROM, now=now, field="from")
    t1 = _parse_instant(q["to"], now=now, field="to") if q.get("to") else now
    if t0 >= t1:
        raise RequestParseError("`from` must be before `to`")
    return t0, t1


def select_granularity(t0: datetime, t1: datetime, override: str | None) -> str:
    """≤2 days → hourly, ≤90 days → daily, else weekly — unless pinned to one of hour/day/week.

    An explicit granularity outside that set is malformed and raises ``RequestParseError`` (→ 400, same as
    a bad from/to); auto-selection applies only when it is absent.
    """
    if override:
        if override not in GRANULARITIES:
            raise RequestParseError(f"granularity must be one of {', '.join(GRANULARITIES)}: {override!r}")
        return override
    span = (t1 - t0).total_seconds()
    if span <= 2 * 86400:
        return "hour"
    if span <= 90 * 86400:
        return "day"
    return "week"
