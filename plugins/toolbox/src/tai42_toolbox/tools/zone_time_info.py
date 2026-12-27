"""The ``zone_time_info`` tool: the local time of a time zone, now or at a given time.

No heavy backing dependency, so this module imports cleanly in the base install.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from tai42_contract.app import tai42_app
from tai42_contract.time_zone import canonical_time_zone

from tai42_toolbox._internal.tools.moment_parts import moment_parts, zoned_parts


@tai42_app.tools.tool(tags={"time"})
async def zone_time_info(time_zone: str, at: str | None = None) -> dict[str, Any]:
    """Return the local time of a time zone, now or at a given time, as a structured object.

    Clock changes (daylight saving time) are taken into account for the day asked about.

    Args:
        time_zone: The IANA name of the zone, e.g. ``"Europe/Paris"``. An unknown name is an error.
        at: The time to look at, in ISO format; omit it for now. With an offset
            (``"2026-07-15T09:00:00Z"``, ``"2026-07-15T09:00:00-04:00"``) it is that moment, told in
            ``time_zone``. Without an offset (``"2026-07-15T09:00:00"``) it is what the clock shows in
            ``time_zone``. On a day the clocks change, a clock time that comes twice is its first
            occurrence, and a clock time that is skipped is read with the offset from before the
            change, so it comes back moved by the change (``02:30`` as ``03:30``).

    Returns:
        ``utc`` and ``local``, the same moment in UTC and in ``time_zone``: each with ``iso``,
        ``timestamp_ms``, ``date``, ``time``, ``weekday`` and the parts from ``year`` to
        ``microsecond``. ``local`` also has ``timezone_name`` and ``utc_offset``, the offset from UTC
        at that moment (e.g. ``"+0200"``).
    """
    zone = ZoneInfo(canonical_time_zone(time_zone))
    moment = datetime.now(UTC) if at is None else datetime.fromisoformat(at)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone)
    utc = moment.astimezone(UTC)
    return {"utc": moment_parts(utc), "local": zoned_parts(utc.astimezone(zone))}
