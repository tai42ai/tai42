"""The one spelling of a form's times: two hour digits, and a clock time read in a named zone."""

from __future__ import annotations

import pytest

from tai42_kit.interactions import written_date_time, written_time


@pytest.mark.parametrize(
    ("typed", "written"), [("9:30", "09:30"), ("9:30:15", "09:30:15"), ("19:30", "19:30"), ("9:3", "9:3"), ("", "")]
)
def test_a_typed_time_is_written_with_two_hour_digits(typed: str, written: str) -> None:
    assert written_time(typed) == written


@pytest.mark.parametrize(
    ("value", "written"),
    [
        ("2026-01-15T09:30", "2026-01-15T09:30:00+01:00"),
        ("2026-07-15T09:30:20", "2026-07-15T09:30:20+02:00"),
        ("2026-01-15T09:30:00Z", "2026-01-15T09:30:00Z"),
        ("2026-02-30T09:30", "2026-02-30T09:30"),
        ("2026-01-15", "2026-01-15"),
    ],
)
def test_a_clock_time_takes_its_zones_offset_on_that_day(value: str, written: str) -> None:
    assert written_date_time(value, "Europe/Paris") == written


def test_a_clock_time_of_no_zone_stays_as_it_is() -> None:
    assert written_date_time("2026-01-15T09:30", None) == "2026-01-15T09:30"
