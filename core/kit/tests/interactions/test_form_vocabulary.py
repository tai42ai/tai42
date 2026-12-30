"""The platform's form vocabulary: the ``visibleWhen`` evaluator, the hidden-field walk and the shared constants."""

from __future__ import annotations

import datetime
import re
import subprocess
import sys
from typing import Any

import pytest

from tai42_kit.interactions import (
    DATE_CONSTRAINT_KEYS,
    FORM_WEEKDAYS,
    FORMAT_PATTERNS,
    RADIO_OPTION_THRESHOLD,
    TIME_OF_KEY,
    TYPED_TIME_PATTERN,
    VISIBLE_WHEN_OPS,
    display_blocks_of,
    display_slot_text,
    drawing_order,
    drawn_number_bounds,
    element_drawing_order,
    evaluate_visible_when,
    field_names_of,
    hidden_fields,
    range_end_floors,
    resolve_moving_dates,
)
from tai42_kit.time_testing import WAIT_TIMEOUT_S


def _properties(predicate: dict[str, object]) -> dict[str, object]:
    return {
        "mode": {"type": "string", "enum": ["a", "b"]},
        "detail": {"type": "string", "visibleWhen": predicate},
    }


def test_evaluate_visible_when():
    assert evaluate_visible_when({"field": "mode", "equals": "a"}, {"mode": "a"}) is True
    assert evaluate_visible_when({"field": "mode", "equals": "a"}, {"mode": "b"}) is False
    assert evaluate_visible_when({"field": "mode", "in": ["a", "b"]}, {"mode": "b"}) is True
    assert evaluate_visible_when({"field": "mode", "notEmpty": True}, {"mode": ""}) is False
    assert evaluate_visible_when({"field": "mode", "notEmpty": True}, {}) is False
    assert evaluate_visible_when({"field": "mode", "notEmpty": True}, {"mode": "x"}) is True


def test_hidden_fields():
    properties = _properties({"field": "mode", "equals": "a"})
    assert hidden_fields(properties, {"mode": "a"}) == set()
    assert hidden_fields(properties, {"mode": "b"}) == {"detail"}


@pytest.mark.parametrize(
    "predicate",
    [
        {},
        {"equals": "a"},
        {"field": "mode"},
        {"field": "mode", "equals": "a", "notEmpty": True},
        {"field": "mode", "in": 5},
    ],
)
def test_a_condition_that_does_not_read_hides_nothing(predicate):
    assert hidden_fields({"detail": {"visibleWhen": predicate}}, {"mode": "b"}) == set()


@pytest.mark.parametrize(
    ("predicate", "values", "visible"),
    [
        ({"field": "kind", "equals": 3}, {"kind": 3}, True),
        ({"field": "kind", "equals": 3}, {"kind": "3"}, False),
        ({"field": "kind", "equals": True}, {}, False),
        ({"field": "kind", "in": ["x", "y"]}, {"kind": "x"}, True),
        ({"field": "kind", "in": ["x", "y"]}, {"kind": "z"}, False),
        ({"field": "kind", "in": ["x", "y"]}, {}, False),
        ({"field": "kind", "notEmpty": True}, {"kind": []}, False),
        ({"field": "kind", "notEmpty": True}, {"kind": {}}, False),
        ({"field": "kind", "notEmpty": True}, {"kind": None}, False),
        ({"field": "kind", "notEmpty": True}, {"kind": 0}, True),
        ({"field": "kind", "notEmpty": True}, {"kind": ["v"]}, True),
    ],
)
def test_each_operator_reads_the_controlling_value(predicate, values, visible):
    assert evaluate_visible_when(predicate, values) is visible


@pytest.mark.parametrize(
    ("operand", "value", "equal"),
    [
        (1, True, False),
        (0, False, False),
        (True, 1, False),
        (False, 0, False),
        (True, True, True),
        (False, False, True),
        (1, 1.0, True),
        ([1], [True], False),
        ([True], [True], True),
        ({"x": 0}, {"x": False}, False),
        ({"x": [True]}, {"x": [True]}, True),
        (None, False, False),
        (None, None, True),
    ],
)
def test_a_condition_compares_json_values_a_boolean_apart_from_a_number(operand: Any, value: Any, equal: bool) -> None:
    assert evaluate_visible_when({"field": "kind", "equals": operand}, {"kind": value}) is equal
    assert evaluate_visible_when({"field": "kind", "in": ["other", operand]}, {"kind": value}) is equal


def test_a_property_without_a_predicate_or_with_a_non_mapping_entry_is_never_hidden():
    properties = {"plain": {"type": "string"}, "odd": "not-a-mapping", "flagged": {"visibleWhen": "nope"}}
    assert hidden_fields(properties, {}) == set()


def _shown_by(field: str, value: str) -> dict[str, object]:
    return {"type": "string", "visibleWhen": {"field": field, "equals": value}}


@pytest.mark.parametrize("names", [("a", "b", "c", "d"), ("d", "c", "b", "a")])
def test_a_field_is_hidden_with_the_field_its_condition_names_through_a_chain(names: tuple[str, ...]) -> None:
    chain = {"a": {"type": "string"}, "b": _shown_by("a", "1"), "c": _shown_by("b", "2"), "d": _shown_by("c", "3")}
    properties = {name: chain[name] for name in names}
    values = {"a": "1", "b": "2", "c": "3", "d": "4"}
    assert hidden_fields(properties, values) == set()
    assert hidden_fields(properties, {**values, "a": "0"}) == {"b", "c", "d"}
    assert hidden_fields(properties, {**values, "b": "0"}) == {"c", "d"}


def test_a_pair_naming_each_other_hides_only_through_a_condition_that_fails() -> None:
    pair = {"a": _shown_by("b", "2"), "b": _shown_by("a", "1")}
    assert hidden_fields(pair, {"a": "1", "b": "2"}) == set()
    assert hidden_fields(pair, {"a": "0", "b": "2"}) == {"a", "b"}
    assert hidden_fields(pair, {"a": "1", "b": "0"}) == {"a", "b"}


def test_a_controller_the_group_does_not_declare_is_judged_by_its_value() -> None:
    properties = {"b": _shown_by("a", "1"), "c": _shown_by("b", "2")}
    assert hidden_fields(properties, {"a": "1", "b": "2"}) == set()
    assert hidden_fields(properties, {"b": "2"}) == {"b", "c"}


def test_the_shared_constants():
    assert set(VISIBLE_WHEN_OPS) == {"equals", "in", "notEmpty"}
    assert RADIO_OPTION_THRESHOLD == 5
    assert DATE_CONSTRAINT_KEYS == ("minDate", "maxDate", "unavailableDates", "rangeStart", "minDays", "maxDays")
    # Indexed by ``date.weekday()``: 2024-01-01 is a Monday.
    assert FORM_WEEKDAYS[datetime.date(2024, 1, 1).weekday()] == "monday"
    assert len(FORM_WEEKDAYS) == 7


@pytest.mark.parametrize(
    ("form_format", "good", "bad"),
    [
        ("date", ["2026-01-02"], ["2026-1-02", "20260102", "2026-01-02T00:00:00Z"]),
        (
            "email",
            ["a@b.co", "first.last@sub.example.org", "a@..b", "a@b..", "a@.b.c"],
            ["dhdhdh", "a@b", "a b@c.de", "a@@b.co", "@b.co", "", "a@.b", "a@b.", "a@..", "a@b.c@d", "a@b.c d"],
        ),
        ("time", ["09:30", "23:59:59"], ["9:30", "09:30:", "0930", "09:30\n"]),
        (
            "date-time",
            ["2026-01-02T03:04:05Z", "2026-01-02t03:04:05.5+02:00"],
            ["2026-01-02 03:04:05Z", "2026-01-02T03:04:05", "2026-01-02T03:04Z"],
        ),
    ],
)
def test_format_patterns_are_one_regex_per_string_format(form_format, good, bad):
    # Anchored with ``^``/``$`` and written in the syntax ECMAScript and Python share, so a browser's
    # ``new RegExp(pattern).test(value)`` and the server's ``re.fullmatch`` decide the same shape.
    pattern = re.compile(FORMAT_PATTERNS[form_format])
    for value in good:
        assert pattern.fullmatch(value), value
    for value in bad:
        assert not pattern.fullmatch(value), value
    assert FORMAT_PATTERNS[form_format].startswith("^")
    assert FORMAT_PATTERNS[form_format].endswith("$")
    assert "\\d" not in FORMAT_PATTERNS[form_format]


def test_a_typed_time_may_have_one_hour_digit():
    typed = re.compile(TYPED_TIME_PATTERN)
    assert all(typed.fullmatch(value) for value in ("09:30", "9:30", "9:30:15"))
    assert not any(typed.fullmatch(value) for value in ("009:30", ":30", "9:3", "930"))


def test_the_email_pattern_judges_a_long_hostile_text_at_once():
    # Each dot of the domain is a place an address could be cut; a pattern that tries them all takes
    # time that grows with the square of their number, far past the bound here. A match under way cannot be
    # stopped in this process, so it runs in a child.
    judged = subprocess.run(
        [
            sys.executable,
            "-c",
            "import re, sys; print(re.fullmatch(sys.argv[1], 'a@' + '.' * 500_000 + '@'))",
            FORMAT_PATTERNS["email"],
        ],
        capture_output=True,
        text=True,
        timeout=WAIT_TIMEOUT_S,
        check=True,
    )
    assert judged.stdout == "None\n"


def test_format_patterns_cover_the_typed_string_formats():
    assert set(FORMAT_PATTERNS) == {"date", "email", "time", "date-time"}


@pytest.mark.parametrize(
    ("prop", "bounds"),
    [
        ({"type": "integer", "minimum": 1.5, "maximum": 9.5}, (2, 9)),
        ({"type": "integer", "minimum": 1.0, "maximum": 3.0}, (1, 3)),
        ({"type": "integer", "minimum": -2.5}, (-2, None)),
        ({"type": "integer", "maximum": -2.5}, (None, -3)),
        ({"type": "number", "minimum": 0.5, "maximum": 1e20}, (0.5, 1e20)),
        ({"type": "number", "minimum": True, "maximum": "9"}, (None, None)),
        ({"type": "integer", "exclusiveMinimum": 0}, (None, None)),
    ],
)
def test_drawn_number_bounds_round_an_integers_bounds_inward(prop, bounds):
    # A control stepping in whole numbers from its minimum admits exactly the schema's whole
    # numbers only when that minimum is itself whole, so an integer's bounds round inward.
    drawn = drawn_number_bounds(prop)
    assert drawn == bounds
    if prop["type"] == "integer":
        assert all(bound is None or type(bound) is int for bound in drawn)


def test_the_date_key_names_are_the_contract_objects():
    from tai42_contract.interactions.models import form_dates

    assert DATE_CONSTRAINT_KEYS is form_dates.DATE_CONSTRAINT_KEYS
    assert FORM_WEEKDAYS is form_dates.FORM_WEEKDAYS
    assert TIME_OF_KEY is form_dates.TIME_OF_KEY
    assert TIME_OF_KEY == "timeOf"


_DATE = {"type": "string", "format": "date"}
_TIME = {"type": "string", "format": "time"}
_TIMED = {
    "start": _DATE,
    "end": {**_DATE, "rangeStart": "start"},
    "start_time": {**_TIME, "timeOf": "start"},
    "end_time": {**_TIME, "timeOf": "end"},
}


def test_drawing_order_puts_each_time_right_after_its_date():
    assert drawing_order(["start", "end", "start_time", "end_time"], _TIMED) == [
        "start",
        "start_time",
        "end",
        "end_time",
    ]


def test_drawing_order_moves_a_time_declared_before_its_date():
    assert drawing_order(["end_time", "start", "end"], _TIMED) == ["start", "end", "end_time"]


def test_drawing_order_keeps_a_form_without_time_of_unchanged():
    properties = {"b": _DATE, "a": {"type": "string"}, "t": _TIME}
    assert drawing_order(["b", "a", "t"], properties) == ["b", "a", "t"]


def test_drawing_order_keeps_a_time_whose_date_is_not_listed_in_place():
    assert drawing_order(["note", "end_time", "start"], {**_TIMED, "note": {"type": "string"}}) == [
        "note",
        "end_time",
        "start",
    ]


def test_drawing_order_is_idempotent():
    once = drawing_order(["end_time", "end", "start_time", "start"], _TIMED)
    assert once == ["end", "end_time", "start", "start_time"]
    assert drawing_order(once, _TIMED) == once


_CHAIN = {"d": _DATE, "t1": {**_TIME, "timeOf": "d"}, "t2": {**_TIME, "timeOf": "t1"}}
_CYCLE = {"a": {**_TIME, "timeOf": "b"}, "b": {**_TIME, "timeOf": "a"}, "c": {"type": "string"}}


def test_drawing_order_keeps_a_time_pointing_at_a_moving_name_in_place():
    # t2 names t1, which itself moves after d: t2 keeps its place, and no name is lost.
    assert drawing_order(["d", "t1", "t2"], _CHAIN) == ["d", "t1", "t2"]
    assert drawing_order(["t2", "t1", "d"], _CHAIN) == ["t2", "d", "t1"]


def test_drawing_order_keeps_a_time_of_cycle_in_place():
    assert drawing_order(["a", "b", "c"], _CYCLE) == ["a", "b", "c"]
    assert drawing_order(["c", "b", "a"], _CYCLE) == ["c", "b", "a"]


def test_drawing_order_of_a_chain_or_cycle_is_idempotent():
    for names, properties in ((["t2", "t1", "d"], _CHAIN), (["c", "b", "a"], _CYCLE)):
        once = drawing_order(names, properties)
        assert drawing_order(once, properties) == once


def _field(name: str) -> dict[str, str]:
    return {"kind": "field", "name": name}


_NOTE = {"kind": "body", "text": "A note"}
_TOTAL = {"kind": "body", "slot": "total"}


def test_element_drawing_order_keeps_a_display_element_between_two_fields() -> None:
    elements = [_field("left"), _NOTE, _field("right")]
    assert element_drawing_order(elements, {}) == [_field("left"), _NOTE, _field("right")]


def test_element_drawing_order_keeps_leading_and_trailing_display_elements() -> None:
    elements = [_NOTE, _field("left"), _TOTAL]
    assert element_drawing_order(elements, {}) == [_NOTE, _field("left"), _TOTAL]


def test_element_drawing_order_draws_a_display_element_between_a_date_and_its_time_after_the_time() -> None:
    elements = [_field("start"), _NOTE, _field("start_time")]
    assert element_drawing_order(elements, _TIMED) == [_field("start"), _field("start_time"), _NOTE]


def test_element_drawing_order_moves_a_time_declared_before_its_date_past_display_elements() -> None:
    elements = [_field("end_time"), _NOTE, _field("end")]
    assert element_drawing_order(elements, _TIMED) == [_NOTE, _field("end"), _field("end_time")]


def test_element_drawing_order_of_display_elements_only_is_unchanged() -> None:
    assert element_drawing_order([_NOTE, _TOTAL], _TIMED) == [_NOTE, _TOTAL]


def test_element_drawing_order_is_idempotent() -> None:
    once = element_drawing_order([_field("end_time"), _NOTE, _field("end"), _field("start"), _TOTAL], _TIMED)
    assert element_drawing_order(once, _TIMED) == once


def test_field_names_of_and_display_blocks_of_split_the_elements_in_order() -> None:
    elements = [_NOTE, _field("left"), _TOTAL, _field("right")]
    assert field_names_of(elements) == ["left", "right"]
    assert display_blocks_of(elements) == [_NOTE, _TOTAL]


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ("Total: 42", "Total: 42"),
        ("", ""),
        (True, "true"),
        (False, "false"),
        (10, "10"),
        (0, "0"),
        (10.0, "10"),
        (-3.0, "-3"),
        (10.5, "10.5"),
        (0.1, "0.1"),
        (-0.0, "0"),
        (5e-05, "0.00005"),
        (1.5e-06, "0.0000015"),
        (1e-07, "1e-7"),
        (-2.5e-08, "-2.5e-8"),
        (1e16, "10000000000000000"),
        (1e21, "1e+21"),
        (1.25e22, "1.25e+22"),
        (123456.789, "123456.789"),
        (10**20, "100000000000000000000"),
        (10**22, "1e+22"),
        (2**53 + 1, "9007199254740992"),
    ],
)
def test_a_display_slot_value_reads_as_the_widget_writes_it(value: str | int | float | bool, text: str) -> None:
    assert display_slot_text(value) == text


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), 10**400])
def test_a_non_finite_display_slot_number_has_no_text(value: float) -> None:
    with pytest.raises(ValueError, match="must be finite"):
        display_slot_text(value)


def _period(**end: object) -> dict[str, object]:
    return {
        "start": {"type": "string", "format": "date"},
        "end": {"type": "string", "format": "date", "rangeStart": "start", **end},
    }


def test_a_range_end_takes_its_starts_date_as_its_floor() -> None:
    assert range_end_floors(_period(), {"start": "2026-05-04"}) == {"end": "2026-05-04"}


def test_a_range_end_floor_is_the_later_of_its_own_min_date_and_the_starts_date() -> None:
    assert range_end_floors(_period(minDate="2026-05-01"), {"start": "2026-05-04"}) == {"end": "2026-05-04"}
    assert range_end_floors(_period(minDate="2026-05-04"), {"start": "2026-05-04"}) == {}
    assert range_end_floors(_period(minDate="2026-05-09"), {"start": "2026-05-04"}) == {}


@pytest.mark.parametrize("start", [None, "", "2026-5-4", "2026-02-30", "soon", 20260504, ["2026-05-04"]])
def test_an_empty_or_unreadable_start_gives_no_floor(start: object) -> None:
    values = {} if start is None else {"start": start}
    assert range_end_floors(_period(), values) == {}


def test_a_hidden_start_gives_no_floor() -> None:
    properties = {
        "mode": {"type": "string", "enum": ["one", "two"]},
        "start": {"type": "string", "format": "date", "visibleWhen": {"field": "mode", "equals": "two"}},
        "end": {"type": "string", "format": "date", "rangeStart": "start"},
    }
    assert range_end_floors(properties, {"mode": "one", "start": "2026-05-04"}) == {}
    assert range_end_floors(properties, {"mode": "two", "start": "2026-05-04"}) == {"end": "2026-05-04"}


def test_a_start_hidden_with_its_controller_gives_no_floor() -> None:
    start = {"type": "string", "format": "date", "visibleWhen": {"field": "kind", "equals": "x"}}
    properties = {**_period(), "mode": {"type": "string"}, "kind": _shown_by("mode", "two"), "start": start}
    values = {"kind": "x", "start": "2026-05-04"}
    assert range_end_floors(properties, {**values, "mode": "one"}) == {}
    assert range_end_floors(properties, {**values, "mode": "two"}) == {"end": "2026-05-04"}


def test_only_a_date_end_is_floored_by_a_date_start() -> None:
    timed_start = {
        "start": {"type": "string", "format": "date-time"},
        "end": {"type": "string", "format": "date", "rangeStart": "start"},
    }
    timed_end = {
        "start": {"type": "string", "format": "date"},
        "end": {"type": "string", "format": "date-time", "rangeStart": "start"},
    }
    assert range_end_floors(timed_start, {"start": "2026-05-04T10:00:00Z"}) == {}
    assert range_end_floors(timed_end, {"start": "2026-05-04"}) == {}


def test_an_end_naming_no_declared_start_gives_no_floor() -> None:
    properties = {"end": {"type": "string", "format": "date", "rangeStart": "start"}}
    assert range_end_floors(properties, {"start": "2026-05-04"}) == {}


def test_moving_dates_are_written_from_the_day_given() -> None:
    schema = {
        "type": "object",
        "properties": {
            "on": {"type": "string", "format": "date", "minDate": "today", "maxDate": "today+30"},
            "at": {"type": "string", "format": "date-time", "minDate": "today-7", "maxDate": "2026-12-31"},
            "note": {"type": "string"},
        },
    }
    written = resolve_moving_dates(schema, datetime.date(2026, 2, 1))
    assert written["properties"] == {
        "on": {"type": "string", "format": "date", "minDate": "2026-02-01", "maxDate": "2026-03-03"},
        "at": {"type": "string", "format": "date-time", "minDate": "2026-01-25", "maxDate": "2026-12-31"},
        "note": {"type": "string"},
    }
    assert schema["properties"]["on"]["minDate"] == "today"


def test_a_closed_period_is_written_as_its_days_in_its_place() -> None:
    closed = ["sunday", {"from": "2026-02-27", "to": "2026-03-02"}, "2026-07-04"]
    schema = {"type": "object", "properties": {"on": {"type": "string", "format": "date", "unavailableDates": closed}}}
    written = resolve_moving_dates(schema, datetime.date(2026, 2, 1))
    assert written["properties"]["on"] == {
        "type": "string",
        "format": "date",
        "unavailableDates": ["sunday", "2026-02-27", "2026-02-28", "2026-03-01", "2026-03-02", "2026-07-04"],
    }
    assert schema["properties"]["on"]["unavailableDates"] is closed


def test_a_closed_period_reaches_the_last_day_of_the_calendar() -> None:
    schema = {"properties": {"on": {"unavailableDates": [{"from": "9999-12-31", "to": "9999-12-31"}]}}}
    written = resolve_moving_dates(schema, datetime.date(2026, 2, 1))
    assert written == {"properties": {"on": {"unavailableDates": ["9999-12-31"]}}}


@pytest.mark.parametrize(
    "unavailable",
    [
        ["2026-07-04", "sunday"],
        "monday",
        [{"from": "2026-07-15", "to": "2026-07-01"}],
        [{"from": "2026-07-01", "to": "today"}],
    ],
)
def test_closed_days_with_no_period_to_write_are_left_to_the_check(unavailable: Any) -> None:
    schema = {"properties": {"on": {"unavailableDates": unavailable}}}
    assert resolve_moving_dates(schema, datetime.date(2026, 2, 1)) is schema


@pytest.mark.parametrize(
    "schema", [{"properties": {"on": {"minDate": "2026-01-01"}, "flag": True}}, {"type": "object"}, {"properties": []}]
)
def test_a_schema_with_no_moving_date_is_returned_as_it_is(schema: dict[str, Any]) -> None:
    assert resolve_moving_dates(schema, datetime.date(2026, 2, 1)) is schema
