"""The one spelling of a form's times: two hour digits, and a clock time read in a named zone."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_kit.interactions import form_with_times_written, with_times_written, written_date_time, written_time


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


_TIME = {"type": "string", "format": "time"}


def _group(**fields: Any) -> dict[str, Any]:
    return {"type": "object", "properties": fields}


def test_a_groups_choices_default_and_condition_are_written() -> None:
    late = {"type": "string", "visibleWhen": {"field": "at", "in": ["9:30", "09:30", "8:15"]}}
    group = {**_group(at={**_TIME, "enum": ["9:30", "14:00"], "default": "9:30"}, late=late), "default": {"at": "9:30"}}
    written = form_with_times_written(_group(day=group, days={"type": "array", "items": group}), None)
    expected = _group(
        at={**_TIME, "default": "09:30", "oneOf": [{"const": "09:30", "title": "9:30"}, {"const": "14:00"}]},
        late={"type": "string", "visibleWhen": {"field": "at", "in": ["09:30", "08:15"]}},
    )
    expected["default"] = {"at": "09:30"}
    assert written == _group(day=expected, days={"type": "array", "items": expected})
    assert form_with_times_written(written, None) is written


def test_a_condition_reads_the_field_of_its_own_group() -> None:
    note = {"type": "string", "visibleWhen": {"field": "at", "equals": "9:30"}}
    written = form_with_times_written(_group(at=_TIME, day=_group(at={"type": "string"}, note=note)), None)
    assert written["properties"]["day"]["properties"]["note"] == note


def test_a_time_two_parts_of_a_field_state_is_written() -> None:
    schema = _group(at={"allOf": [_TIME, {"enum": ["9:30"]}]})
    assert form_with_times_written(schema, None)["properties"]["at"]["allOf"][1] == {"enum": ["09:30"]}
    assert with_times_written(schema, {"at": "9:30"}, None) == {"at": "09:30"}


def test_a_schema_shared_by_a_time_and_a_text_stays() -> None:
    listed = {"type": "string", "enum": ["9:30"]}
    schema = {**_group(at={"$ref": "#/$defs/L", "format": "time"}, text={"$ref": "#/$defs/L"}), "$defs": {"L": listed}}
    assert form_with_times_written(schema, None) is schema


def test_a_version_without_const_keeps_its_enum() -> None:
    draft = {"$schema": "http://json-schema.org/draft-04/schema#", **_group(at={**_TIME, "enum": ["9:30"]})}
    assert form_with_times_written(draft, None)["properties"]["at"] == {**_TIME, "enum": ["09:30"]}


def test_a_form_that_refers_to_itself_is_written_as_deep_as_its_values() -> None:
    node = _group(at={**_TIME, "enum": ["9:30"]}, below={"$ref": "#/$defs/N"})
    schema = {"$ref": "#/$defs/N", "$defs": {"N": node, "Loop": {"anyOf": [{"$ref": "#/$defs/Loop"}, _TIME]}}}
    values = {"at": "9:30", "below": {"at": "9:30", "below": {"at": "9:30"}}}
    assert with_times_written(schema, values, None) == {
        "at": "09:30",
        "below": {"at": "09:30", "below": {"at": "09:30"}},
    }
    loop = {**schema, "$ref": "#/$defs/L2"}
    loop["$defs"] = {**schema["$defs"], "L2": _group(at={"$ref": "#/$defs/Loop"})}
    form_with_times_written(loop, None)


@pytest.mark.parametrize(
    ("shapes", "values", "written"),
    [
        # The shape is told by its tag, by the fields that came, or not at all.
        (
            [_group(kind={"const": "a"}, at=_TIME), _group(kind={"const": "b"}, at={"type": "string"})],
            {"kind": "a", "at": "9:30"},
            {"kind": "a", "at": "09:30"},
        ),
        (
            [_group(kind={"const": "a"}, at=_TIME), _group(kind={"const": "b"}, at={"type": "string"})],
            {"kind": "b", "at": "9:30"},
            {"kind": "b", "at": "9:30"},
        ),
        (
            [
                {**_group(at={"type": "string"}), "required": ["x"]},
                {**_group(at=_TIME, until=_TIME), "required": ["y"]},
            ],
            {"at": "9:30", "until": "9:45"},
            {"at": "09:30", "until": "09:45"},
        ),
        (
            [_group(at=_TIME, until=_TIME), _group(at={"type": "string"}, until=_TIME)],
            {"at": "9:30", "until": "9:45"},
            {"at": "9:30", "until": "09:45"},
        ),
    ],
)
def test_a_value_of_several_shapes_is_written_by_the_one_it_has(
    shapes: list[dict[str, Any]], values: dict[str, str], written: dict[str, str]
) -> None:
    assert with_times_written(_group(day={"oneOf": shapes}), {"day": values}, None) == {"day": written}


def test_a_value_that_may_be_a_time_or_a_text_stays() -> None:
    either = _group(at={"anyOf": [_TIME, {"type": "string"}]}, maybe={"anyOf": [_TIME, {"type": "null"}]})
    assert with_times_written(either, {"at": "9:30", "maybe": "9:30"}, None) == {"at": "9:30", "maybe": "09:30"}


def test_a_shape_named_by_a_reference_is_told_by_its_tag() -> None:
    timed, plain = _group(kind={"const": "a"}, at=_TIME), _group(kind={"const": "b"}, at={"type": "string"})
    schema = {
        **_group(day={"oneOf": [{"$ref": "#/$defs/A"}, {"$ref": "#/$defs/B"}]}),
        "$defs": {"A": timed, "B": plain},
    }
    for kind, written in (("a", "09:30"), ("b", "9:30")):
        values = {"day": {"kind": kind, "at": "9:30"}}
        assert with_times_written(schema, values, None) == {"day": {"kind": kind, "at": written}}


def test_choices_without_a_time_and_a_deep_answer_are_read_at_once() -> None:
    either = [{"anyOf": [{"required": [f"a{n}"]}, {"required": [f"b{n}"]}]} for n in range(40)]
    node = _group(at={**_TIME, "enum": ["9:30"]}, below={"anyOf": [{"$ref": "#/$defs/N"}, {"type": "null"}]})
    schema = {**_group(top={"$ref": "#/$defs/N"}), "allOf": either, "$defs": {"N": node}}
    values: dict[str, Any] = {"at": "9:30"}
    expected: dict[str, Any] = {"at": "09:30"}
    for _ in range(25):
        values, expected = {"at": "9:30", "below": values}, {"at": "09:30", "below": expected}
    assert with_times_written(schema, {"top": values}, None) == {"top": expected}


def test_a_form_no_check_has_read_yet_is_refused_by_name() -> None:
    either = {"anyOf": [_group(at=_TIME), {"type": "no such type"}], "default": {"at": "9:30"}}
    deep: dict[str, Any] = _TIME
    for _ in range(3000):
        deep = _group(at=deep)
    for schema, said in ((_group(day=either), "form schema"), (deep, "nests too deeply")):
        with pytest.raises(ValueError, match=said):
            form_with_times_written(schema, None)
