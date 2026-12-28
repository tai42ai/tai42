"""A form's values and their text as they enter a conversation: each time in its one spelling."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_kit.interactions import entered_form

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "at": {"type": "string", "format": "time", "title": "At"},
        "when": {"type": "string", "format": "date-time", "title": "When"},
        "note": {"type": "string"},
    },
}


def test_the_values_and_their_text_hold_the_same_written_times() -> None:
    entered = entered_form({"at": "9:30", "when": "2026-07-01T09:30", "note": "9:30"}, _SCHEMA, "Europe/Paris")
    assert entered.form == {"at": "09:30", "when": "2026-07-01T09:30:00+02:00", "note": "9:30"}
    assert entered.text == "At: 09:30\nWhen: 2026-07-01T09:30:00+02:00\nnote: 9:30"


def test_values_of_no_known_schema_enter_as_they_came() -> None:
    entered = entered_form({"at": "9:30"}, None, None)
    assert entered.form == {"at": "9:30"}
    assert entered.text == "at: 9:30"


def test_values_no_field_of_the_form_takes_enter_as_they_came() -> None:
    entered = entered_form({"at": 7, "other": "9:30"}, _SCHEMA, None)
    assert entered.form == {"at": 7, "other": "9:30"}


def test_a_field_the_values_hide_is_in_neither_the_values_nor_the_text() -> None:
    shown = {"visibleWhen": {"field": "at", "equals": "9:30"}}
    schema = {
        "type": "object",
        "properties": {
            "at": {"type": "string", "format": "time"},
            "team": {"type": "string", **shown},
            "agree": {"type": "boolean", **shown},
        },
    }
    held = {"team": "blue", "agree": False, "other": "x"}

    # The condition reads the time as it came, and the time is written after.
    entered = entered_form({"at": "9:30", **held}, schema, None)
    assert entered.form == {"at": "09:30", **held}

    entered = entered_form({"at": "10:00", **held}, schema, None)
    assert entered.form == {"at": "10:00", "other": "x"}
    assert entered.text == "at: 10:00\nother: x"


@pytest.mark.parametrize(
    ("time_format", "picks", "written"),
    [
        ("time", ["9:30", "14:00"], "09:30"),
        ("time", ["09:30", "14:00"], "09:30"),
        ("date-time", ["2026-07-01T09:30", "2026-07-02T09:30"], "2026-07-01T09:30:00+02:00"),
        ("date-time", ["2026-07-01T09:30:00Z", "2026-07-02T09:30:00Z"], "2026-07-01T09:30:00Z"),
    ],
)
def test_a_field_shown_for_a_time_of_a_list_enters_with_it(time_format: str, picks: list[str], written: str) -> None:
    schema = {
        "type": "object",
        "properties": {
            "at": {"type": "string", "format": time_format, "enum": picks},
            "note": {"type": "string", "visibleWhen": {"field": "at", "equals": picks[0]}},
        },
    }

    assert entered_form({"at": picks[0], "note": "x"}, schema, "Europe/Paris").form == {"at": written, "note": "x"}
    assert "note" not in entered_form({"at": picks[1], "note": "x"}, schema, "Europe/Paris").form
