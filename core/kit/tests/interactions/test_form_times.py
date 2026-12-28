"""The one spelling of a form's times: two hour digits, and a clock time read in a named zone."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_kit.interactions import form_with_times_written, written_date_time, written_time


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


def test_a_choice_whose_spelling_changes_keeps_the_words_it_was_listed_with() -> None:
    at = {"type": "string", "format": "time", "enum": ["9:30", "14:00", "09:30"]}
    named = {"type": "string", "format": "time", "oneOf": [{"const": "9:30", "title": "Early"}, {"const": "8:15"}]}
    written = form_with_times_written({"type": "object", "properties": {"at": at, "named": named}}, None)
    assert written["properties"] == {
        "at": {"type": "string", "format": "time", "oneOf": [{"const": "09:30", "title": "9:30"}, {"const": "14:00"}]},
        "named": {**named, "oneOf": [{"const": "09:30", "title": "Early"}, {"const": "08:15", "title": "8:15"}]},
    }
    assert form_with_times_written(written, None) is written


def test_a_default_is_written_as_the_choice_it_names() -> None:
    at = {"type": "string", "format": "time", "enum": ["9:30", "14:00"], "default": "9:30"}
    many = {"type": "array", "items": {"type": "string", "format": "time"}, "default": ["9:30"]}
    written = form_with_times_written({"properties": {"at": at, "many": many}}, None)
    assert [written["properties"][name]["default"] for name in ("at", "many")] == ["09:30", ["09:30"]]


def test_a_list_that_also_offers_null_keeps_its_shape() -> None:
    at = {"type": ["string", "null"], "format": "time", "enum": ["9:30", None]}
    written = form_with_times_written({"properties": {"at": at}}, None)
    assert written["properties"]["at"] == {**at, "enum": ["09:30", None]}


@pytest.mark.parametrize(
    "schema",
    [
        {},
        {"properties": {"at": True}},
        {"properties": {"at": {"type": "string", "enum": ["9:30", "09:30"]}}},
        {"properties": {"at": {"type": "string", "format": "time", "enum": ["09:30"]}}},
        {"properties": {"at": {"type": "string"}, "note": {"visibleWhen": {"field": "at", "equals": "9:30"}}}},
        {"properties": {"note": {"visibleWhen": {"field": "gone", "in": ["9:30"]}}}},
    ],
)
def test_a_form_with_no_time_to_write_is_returned_itself(schema: dict[str, Any]) -> None:
    assert form_with_times_written(schema, "Europe/Paris") is schema
