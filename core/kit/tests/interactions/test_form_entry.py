"""A form's values and their text as they enter a conversation: each time in its one spelling."""

from __future__ import annotations

from typing import Any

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
