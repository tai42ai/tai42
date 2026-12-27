"""Tests for the ``zone_time_info`` tool: the local reading of a zone now, at a moment and at a clock time."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from tai42_toolbox.tools.zone_time_info import zone_time_info


def _info(time_zone: str, at: str | None = None) -> dict[str, Any]:
    return asyncio.run(zone_time_info(time_zone, at))


def test_a_moment_is_read_in_the_zone() -> None:
    assert _info("Asia/Kolkata", "2026-01-31T20:15:30Z") == {
        "utc": {
            "iso": "2026-01-31T20:15:30+00:00",
            "timestamp_ms": 1769890530000,
            "date": "2026-01-31",
            "time": "20:15:30",
            "weekday": "Saturday",
            "year": 2026,
            "month": 1,
            "day": 31,
            "hour": 20,
            "minute": 15,
            "second": 30,
            "microsecond": 0,
        },
        "local": {
            "iso": "2026-02-01T01:45:30+05:30",
            "timestamp_ms": 1769890530000,
            "timezone_name": "Asia/Kolkata",
            "utc_offset": "+0530",
            "date": "2026-02-01",
            "time": "01:45:30",
            "weekday": "Sunday",
            "year": 2026,
            "month": 2,
            "day": 1,
            "hour": 1,
            "minute": 45,
            "second": 30,
            "microsecond": 0,
        },
    }


@pytest.mark.parametrize(
    ("at", "utc", "local"),
    [
        # The offset is the one of the given day, not of today.
        ("2026-01-15T09:00", "2026-01-15T08:00:00+00:00", "2026-01-15T09:00:00+01:00"),
        ("2026-07-15T09:00", "2026-07-15T07:00:00+00:00", "2026-07-15T09:00:00+02:00"),
        # The clocks go from 02:00 to 03:00 on this day, and from 03:00 back to 02:00 on the next.
        ("2026-03-29T02:30", "2026-03-29T01:30:00+00:00", "2026-03-29T03:30:00+02:00"),
        ("2026-10-25T02:30", "2026-10-25T00:30:00+00:00", "2026-10-25T02:30:00+02:00"),
        # A moment with an offset of its own is told in the zone asked for.
        ("2026-07-15T09:00-04:00", "2026-07-15T13:00:00+00:00", "2026-07-15T15:00:00+02:00"),
    ],
)
def test_a_clock_time_is_the_zones_and_a_moment_keeps_its_offset(at: str, utc: str, local: str) -> None:
    info = _info("Europe/Paris", at)
    assert (info["utc"]["iso"], info["local"]["iso"]) == (utc, local)


def test_without_a_time_it_is_now() -> None:
    before = datetime.now(UTC)
    info = _info("America/New_York")
    after = datetime.now(UTC)

    assert before <= datetime.fromisoformat(info["utc"]["iso"]) <= after
    assert datetime.fromisoformat(info["local"]["iso"]) == datetime.fromisoformat(info["utc"]["iso"])
    assert info["local"]["timezone_name"] == "America/New_York"


def test_an_unknown_zone_is_refused_by_its_name() -> None:
    with pytest.raises(ValueError, match="'Europe/Atlantis' is not an IANA time zone"):
        _info("Europe/Atlantis")


def test_a_text_that_is_no_time_is_refused() -> None:
    with pytest.raises(ValueError, match="'tomorrow'"):
        _info("Europe/Paris", "tomorrow")


def test_registration(load_registrations: Callable[[str], Any]) -> None:
    app = load_registrations("tai42_toolbox.tools.zone_time_info")
    assert set(app.tools.registered) == {"zone_time_info"}
