"""The one form-shape check: every failing field with a typed kind, its bound and a plain sentence.

``form_shape_errors`` is the callable behind the ``tai42_app.interactions.form_shape_errors`` facet;
the answer door refuses a FORM answer with its first error, so the in-form checks and the door share
one owner of the rules and of the words.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import AnswerFormat, FormShapeError, FormShapeKind, QuestionFormat

from tai42_skeleton.app.instance import app
from tai42_skeleton.interactions.answer_check import check_answer
from tai42_skeleton.interactions.form_shape_words import shape_sentence
from tai42_skeleton.interactions.form_shapes import form_shape_errors, scan_form_shapes


def _form(schema: dict[str, Any], **payload: Any) -> QuestionFormat:
    return QuestionFormat(answer_format=AnswerFormat.FORM, format_payload={"schema": schema, **payload})


def _kinds(errors: list[FormShapeError]) -> dict[str, tuple[FormShapeKind, dict[str, Any], str]]:
    return {error.field: (error.kind, error.params, error.message) for error in errors}


_EVERY_KIND = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "count": {"type": "integer"},
        "ratio": {"type": "number"},
        "code": {"type": "string", "pattern": "^[0-9]{4}$"},
        "email": {"type": "string", "format": "email"},
        "at": {"type": "string", "format": "time"},
        "stamp": {"type": "string", "format": "date-time"},
        "day": {"type": "string", "format": "date"},
        "nick": {"type": "string", "minLength": 3},
        "note": {"type": "string", "maxLength": 4},
        "qty": {"type": "integer", "minimum": 1},
        "cap": {"type": "number", "maximum": 9.5},
        "tags": {"type": "array", "items": {"type": "string"}, "minItems": 2},
        "few": {"type": "array", "items": {"type": "string"}, "maxItems": 1},
        "size": {"type": "string", "enum": ["s", "m"]},
        "after": {"type": "string", "format": "date", "minDate": "2026-01-01"},
        "before": {"type": "string", "format": "date", "maxDate": "2026-12-31"},
        "open": {"type": "string", "format": "date", "unavailableDates": ["sunday"]},
        "start": {"type": "string", "format": "date"},
        "end": {"type": "string", "format": "date", "rangeStart": "start", "minDays": 2, "maxDays": 5},
        "even": {"type": "integer", "multipleOf": 2},
    },
    "required": ["name"],
}

_EVERY_BAD_VALUE = {
    "count": 1.5,
    "ratio": "lots",
    "code": "12a4",
    "email": "dhdhdh",
    "at": "25:30",
    "stamp": "2026-01-02T03:04:05",
    "day": "2026-02-30",
    "nick": "ab",
    "note": "toolong",
    "qty": 0,
    "cap": 10,
    "tags": ["one"],
    "few": ["a", "b"],
    "size": "xl",
    "after": "2025-12-31",
    "before": "2027-01-01",
    "open": "2026-10-18",
    "start": "2026-03-10",
    "end": "2026-03-20",
    "even": 3,
}


def test_one_error_per_field_with_its_kind_bound_and_sentence():
    errors = form_shape_errors(_form(_EVERY_KIND), _EVERY_BAD_VALUE)
    # Every field but the range start (its end carries the range's error) fails, in schema order.
    assert [error.field for error in errors] == [name for name in _EVERY_KIND["properties"] if name != "start"]
    assert _kinds(errors) == {
        "name": (FormShapeKind.REQUIRED, {}, "This field is required"),
        "count": (FormShapeKind.TYPE, {"type": "integer"}, "Enter a whole number"),
        "ratio": (FormShapeKind.TYPE, {"type": "number"}, "Enter a number"),
        "code": (FormShapeKind.PATTERN, {"pattern": "^[0-9]{4}$"}, "This value is not in the expected form"),
        "email": (FormShapeKind.FORMAT, {"format": "email"}, "Enter a valid email address"),
        "at": (FormShapeKind.FORMAT, {"format": "time"}, "Enter a time as HH:MM"),
        "stamp": (FormShapeKind.FORMAT, {"format": "date-time"}, "Enter a date and time with its time zone"),
        "day": (FormShapeKind.FORMAT, {"format": "date"}, "Enter a date as YYYY-MM-DD"),
        "nick": (FormShapeKind.MIN_LENGTH, {"minLength": 3}, "Enter at least 3 characters"),
        "note": (FormShapeKind.MAX_LENGTH, {"maxLength": 4}, "Enter at most 4 characters"),
        "qty": (FormShapeKind.MINIMUM, {"minimum": 1}, "Enter a number of at least 1"),
        "cap": (FormShapeKind.MAXIMUM, {"maximum": 9.5}, "Enter a number of at most 9.5"),
        "tags": (FormShapeKind.MIN_ITEMS, {"minItems": 2}, "Choose at least 2 options"),
        "few": (FormShapeKind.MAX_ITEMS, {"maxItems": 1}, "Choose at most 1 option"),
        "size": (FormShapeKind.ENUM, {}, "Choose one of the offered options"),
        "after": (FormShapeKind.MIN_DATE, {"minDate": "2026-01-01"}, "Choose a date on or after 2026-01-01"),
        "before": (FormShapeKind.MAX_DATE, {"maxDate": "2026-12-31"}, "Choose a date on or before 2026-12-31"),
        "open": (FormShapeKind.DATE_UNAVAILABLE, {"date": "2026-10-18"}, "That date is unavailable, choose another"),
        "end": (
            FormShapeKind.RANGE_SPAN,
            {"minDays": 2, "maxDays": 5, "days": 11},
            "Choose between 2 and 5 days",
        ),
        "even": (FormShapeKind.OTHER, {"keyword": "multipleOf"}, "Not an accepted value"),
    }


def test_a_time_of_a_one_digit_hour_is_a_time():
    schema = {"type": "object", "properties": {"at": {"type": "string", "format": "time"}, "note": {"type": "string"}}}
    assert form_shape_errors(_form(schema), {"at": "9:30"}) == []
    assert check_answer(_form(schema), {"at": "9:30", "note": "9:30"}) == {"at": "09:30", "note": "9:30"}
    assert check_answer(_form(schema), {"at": "9:30:15"}) == {"at": "09:30:15"}


def test_a_conforming_answer_has_no_error():
    good = {
        "name": "alice",
        "count": 2,
        "ratio": 0.5,
        "code": "1234",
        "email": "alice@example.org",
        "at": "09:30",
        "stamp": "2026-01-02T03:04:05Z",
        "day": "2026-02-28",
        "nick": "abc",
        "note": "ok",
        "qty": 1,
        "cap": 9.5,
        "tags": ["a", "b"],
        "few": ["a"],
        "size": "s",
        "after": "2026-01-01",
        "before": "2026-12-31",
        "open": "2026-10-19",
        "start": "2026-03-10",
        "end": "2026-03-12",
        "even": 4,
    }
    assert form_shape_errors(_form(_EVERY_KIND), good) == []


def test_range_order_and_the_one_sided_span_sentences():
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date", "rangeStart": "start", "minDays": 3},
            "back": {"type": "string", "format": "date"},
            "until": {"type": "string", "format": "date", "rangeStart": "back", "maxDays": 2},
        },
    }
    errors = form_shape_errors(
        _form(schema), {"start": "2026-03-10", "end": "2026-03-09", "back": "2026-03-01", "until": "2026-03-05"}
    )
    assert _kinds(errors) == {
        "end": (
            FormShapeKind.RANGE_ORDER,
            {"rangeStart": "start", "by": "date"},
            "The end date must be on or after the start date",
        ),
        "until": (FormShapeKind.RANGE_SPAN, {"maxDays": 2, "days": 5}, "Choose at most 2 days"),
    }
    errors = form_shape_errors(_form(schema), {"start": "2026-03-10", "end": "2026-03-11"})
    assert _kinds(errors)["end"] == (FormShapeKind.RANGE_SPAN, {"minDays": 3, "days": 2}, "Choose at least 3 days")


@pytest.mark.parametrize(
    ("bound", "text"),
    [
        (10.0, "10"),
        (9.5, "9.5"),
        (5e-05, "0.00005"),
        (1e-07, "1e-7"),
        (1e21, "1e+21"),
        (10**22, "10000000000000000000000"),
    ],
)
def test_a_number_bound_reads_as_a_display_slot_writes_it(bound: float, text: str):
    # A float bound is written as the web widget writes a number; an integer bound keeps every digit.
    assert shape_sentence(FormShapeKind.MINIMUM, {"minimum": bound}) == f"Enter a number of at least {text}"


def test_singular_counts_read_as_one():
    schema = {
        "type": "object",
        "properties": {
            "a": {"type": "string", "minLength": 1},
            "b": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        },
    }
    assert [error.message for error in form_shape_errors(_form(schema), {"a": "", "b": []})] == [
        "Enter at least 1 character",
        "Choose at least 1 option",
    ]


def test_an_array_item_fault_is_the_array_fields_error():
    schema = {"type": "object", "properties": {"picks": {"type": "array", "items": {"type": "string", "enum": ["x"]}}}}
    assert _kinds(form_shape_errors(_form(schema), {"picks": ["x", "y"]})) == {
        "picks": (FormShapeKind.ENUM, {}, "Choose one of the offered options")
    }


def test_partial_demands_nothing_and_checks_only_what_is_present():
    errors = form_shape_errors(_form(_EVERY_KIND), {"email": "dhdhdh"}, partial=True)
    assert _kinds(errors) == {"email": (FormShapeKind.FORMAT, {"format": "email"}, "Enter a valid email address")}
    assert form_shape_errors(_form(_EVERY_KIND), {}, partial=True) == []


_EMPTIED = {
    "type": "object",
    "properties": {
        "email": {"type": "string", "format": "email"},
        "tags": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        "agree": {"type": "boolean"},
        "count": {"type": "integer"},
        "note": {"type": "string"},
        "more": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["email", "tags", "agree", "count", "extra"],
}


def test_an_empty_text_or_list_leaves_a_required_field_unanswered():
    values = {"email": "", "tags": [], "agree": False, "count": 0, "note": "", "more": [], "extra": ""}
    missing = (FormShapeKind.REQUIRED, {}, shape_sentence(FormShapeKind.REQUIRED, {}))
    assert _kinds(form_shape_errors(_form(_EMPTIED), values)) == {"email": missing, "tags": missing}
    assert _kinds(form_shape_errors(_form(_EMPTIED), values, fields=["tags", "note"])) == {"tags": missing}


def test_a_typed_list_of_blank_lines_alone_is_no_answer():
    prop = {"type": "array", "items": {"type": "string"}, "minItems": 2}
    question = _form({"type": "object", "properties": {"names": prop}, "required": ["names"]})
    assert [error.kind for error in form_shape_errors(question, {"names": ["", " "]})] == [FormShapeKind.REQUIRED]
    assert form_shape_errors(question, {"names": ["Ann", ""]}) == []


def test_a_blank_pick_of_a_choice_list_stays_an_answer():
    items = {"type": "string", "enum": [" ", "a"]}
    question = _form({"type": "object", "properties": {"v": {"type": "array", "items": items}}, "required": ["v"]})
    assert form_shape_errors(question, {"v": [" "]}) == []


def test_fields_restrict_the_check_to_one_step():
    errors = form_shape_errors(_form(_EVERY_KIND), _EVERY_BAD_VALUE, fields=["qty", "email"])
    assert [error.field for error in errors] == ["email", "qty"]
    # ``required`` is restricted to the named fields too.
    assert form_shape_errors(_form(_EVERY_KIND), {}, fields=["qty"]) == []


def test_a_range_end_on_this_step_reads_its_start_from_an_earlier_step():
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date", "rangeStart": "start"},
        },
    }
    errors = form_shape_errors(_form(schema), {"start": "2026-03-10", "end": "2026-03-01"}, fields=["end"])
    assert [(error.field, error.kind) for error in errors] == [("end", FormShapeKind.RANGE_ORDER)]


_TIMED_RANGE = {
    "type": "object",
    "properties": {
        "start": {"type": "string", "format": "date"},
        "end": {"type": "string", "format": "date", "rangeStart": "start"},
        "start_time": {"type": "string", "format": "time", "timeOf": "start"},
        "end_time": {"type": "string", "format": "time", "timeOf": "end"},
    },
}


def test_a_same_day_earlier_end_time_is_the_end_times_error_with_the_time_sentence():
    answer = {"start": "2026-03-10", "end": "2026-03-10", "start_time": "10:00", "end_time": "09:00"}
    assert _kinds(form_shape_errors(_form(_TIMED_RANGE), answer)) == {
        "end_time": (
            FormShapeKind.RANGE_ORDER,
            {"rangeStart": "start", "by": "time"},
            "The end time must be on or after the start time",
        )
    }
    errors = form_shape_errors(_form(_TIMED_RANGE), answer, fields=["end", "end_time"])
    assert [(error.field, error.kind) for error in errors] == [("end_time", FormShapeKind.RANGE_ORDER)]


def test_shape_sentence_reads_the_order_by_date_or_by_time():
    by_date = "The end date must be on or after the start date"
    assert shape_sentence(FormShapeKind.RANGE_ORDER, {"by": "date"}) == by_date
    assert (
        shape_sentence(FormShapeKind.RANGE_ORDER, {"by": "time"}) == "The end time must be on or after the start time"
    )
    assert shape_sentence(FormShapeKind.RANGE_ORDER, {}) == by_date


def test_a_hidden_field_is_neither_demanded_nor_checked():
    schema = {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["mail", "none"]},
            "email": {"type": "string", "format": "email", "visibleWhen": {"field": "mode", "equals": "mail"}},
        },
        "required": ["mode", "email"],
    }
    assert form_shape_errors(_form(schema), {"mode": "none", "email": "dhdhdh"}) == []
    assert [error.kind for error in form_shape_errors(_form(schema), {"mode": "mail"})] == [FormShapeKind.REQUIRED]


@pytest.mark.parametrize("grouped", [False, True])
def test_a_field_whose_controller_is_hidden_is_neither_demanded_nor_kept(grouped: bool):
    text = {"type": "string"}
    fields = {
        "type": "object",
        "properties": {
            "m": text,
            "k": {**text, "visibleWhen": {"field": "m", "equals": "a"}},
            "d": {**text, "maxLength": 3, "visibleWhen": {"field": "k", "equals": "x"}},
        },
        "required": ["d"],
    }
    question = _form({"type": "object", "properties": {"g": fields}} if grouped else fields)

    def sent(**values: str) -> dict[str, Any]:
        return {"g": values} if grouped else values

    assert form_shape_errors(question, sent(m="b", k="x")) == []
    assert form_shape_errors(question, sent(m="b", k="x", d="too long")) == []
    assert check_answer(question, sent(m="b", k="x", d="y")) == sent(m="b")
    assert len(form_shape_errors(question, sent(m="a", k="x"))) == 1
    assert len(form_shape_errors(question, sent(m="a", k="x", d="too long"))) == 1


def _fields(*required: str, **properties: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(required)}


def _shown_by(field: str, value: str) -> dict[str, Any]:
    return {"type": "string", "visibleWhen": {"field": field, "equals": value}}


def test_an_absent_field_is_not_demanded_where_any_part_the_form_joins_hides_it():
    text = {"type": "string"}
    parts = {
        "the field": [_fields(m=text, d=text), _fields("d", d=_shown_by("m", "a"))],
        "its controller": [
            _fields(m=text, k=text),
            _fields(k=_shown_by("m", "a")),
            _fields("d", d=_shown_by("k", "x")),
        ],
    }
    for joined in parts.values():
        question = _form({"type": "object", "allOf": joined})
        assert form_shape_errors(question, {"m": "b", "k": "x"}) == []
        assert [error.field for error in form_shape_errors(question, {"m": "a", "k": "x"})] == ["d"]


@pytest.mark.parametrize("order", [1, -1])
def test_an_absent_field_is_demanded_by_the_shape_the_answer_has(order: int):
    text = {"type": "string"}
    hiding = _fields("kind", kind={"const": "a"}, k=_shown_by("m", "1"))
    showing = _fields("kind", kind={"const": "b"}, k=text, d=_shown_by("k", "x"))
    question = _form({**_fields("d", m=text, kind=text), "anyOf": [hiding, showing][::order]})
    answer = {"kind": "b", "m": "2", "k": "x"}
    assert [error.field for error in form_shape_errors(question, answer)] == ["d"]
    assert form_shape_errors(question, {**answer, "d": "y"}) == []


def test_per_send_options_and_reaction_fed_choices():
    schema = {
        "type": "object",
        "properties": {"slot": {"type": "string"}, "fed": {"type": "string"}},
    }
    data = {"options": {"slot": [{"value": "9am"}], "fed": [{"value": "x"}]}}
    question = _form(schema, data=data, reactions={"choices": ["fed"], "submitted": True})
    errors = form_shape_errors(question, {"slot": "10am", "fed": "anything"})
    assert _kinds(errors) == {"slot": (FormShapeKind.ENUM, {}, "Choose one of the offered options")}


def test_an_exclusive_bound_is_another_keyword():
    schema = {"type": "object", "properties": {"n": {"type": "number", "exclusiveMinimum": 0}}}
    assert _kinds(form_shape_errors(_form(schema), {"n": 0})) == {
        "n": (FormShapeKind.OTHER, {"keyword": "exclusiveMinimum"}, "Not an accepted value")
    }


def test_a_question_that_is_not_a_form_with_a_schema_is_refused():
    with pytest.raises(ValueError, match="FORM question"):
        form_shape_errors(QuestionFormat(answer_format=AnswerFormat.FREE, format_payload={"schema": {}}), {})
    with pytest.raises(ValueError, match="object schema"):
        form_shape_errors(QuestionFormat(answer_format=AnswerFormat.FORM, format_payload={}), {})


@pytest.mark.parametrize("kind", list(FormShapeKind))
def test_every_kind_has_a_plain_sentence_even_without_its_bound(kind):
    sentence = shape_sentence(kind, {})
    assert isinstance(sentence, str)
    assert sentence
    assert "{" not in sentence


class _StepSurface:
    """A neutral, test-only form surface: it holds a stepped form and asks the platform facet alone.

    It is no copy of any channel: it knows nothing of a vendor's controls or caps. It checks one step
    before advancing and the whole answer before submitting, and words each failing field with the
    caller's sentence when one is given, else the platform's.
    """

    def __init__(self, question: QuestionFormat, steps: list[list[str]], words: dict[str, str]) -> None:
        self.question = question
        self.steps = steps
        self.words = words

    def advance(self, step: int, values: dict[str, Any]) -> dict[str, str]:
        errors = tai42_app.interactions.form_shape_errors(self.question, values, fields=self.steps[step], partial=True)
        return {error.field: self.words.get(error.field, error.message) for error in errors}

    def submit(self, values: dict[str, Any]) -> dict[str, tuple[FormShapeKind, dict[str, Any]]]:
        return {
            error.field: (error.kind, error.params)
            for error in tai42_app.interactions.form_shape_errors(self.question, values)
        }


def test_a_neutral_surface_checks_a_stepped_form_through_the_facet_alone():
    surface = _StepSurface(
        _form(_EVERY_KIND),
        [
            ["name", "email", "qty"],
            [name for name in _EVERY_KIND["properties"] if name not in ("name", "email", "qty")],
        ],
        {"email": "Use your work address"},
    )
    with tai42_app.bound(app):
        assert surface.advance(0, {"email": "dhdhdh", "qty": 0}) == {
            "email": "Use your work address",
            "qty": "Enter a number of at least 1",
        }
        assert surface.advance(0, {"email": "alice@example.org", "qty": 2}) == {}
        submitted = surface.submit({"email": "alice@example.org", "qty": 2, **_EVERY_BAD_VALUE})
    assert submitted["name"] == (FormShapeKind.REQUIRED, {})
    assert submitted["qty"] == (FormShapeKind.MINIMUM, {"minimum": 1})
    assert submitted["end"] == (FormShapeKind.RANGE_SPAN, {"minDays": 2, "maxDays": 5, "days": 11})
    assert len(submitted) == len(_EVERY_KIND["properties"]) - 1


def test_a_required_name_the_form_declares_no_property_for_is_demanded():
    schema = {"type": "object", "properties": {"size": {"type": "string"}}, "required": ["sizes", "size"]}
    missing = (FormShapeKind.REQUIRED, {}, shape_sentence(FormShapeKind.REQUIRED, {}))
    assert _kinds(form_shape_errors(_form(schema), {})) == {"size": missing, "sizes": missing}
    assert _kinds(form_shape_errors(_form(schema), {"size": "m"})) == {"sizes": missing}
    allowed = {**schema, "additionalProperties": {"type": "string"}}
    assert _kinds(form_shape_errors(_form(allowed), {"size": "m"})) == {"sizes": missing}
    assert form_shape_errors(_form(allowed), {"size": "m", "sizes": "m, l"}) == []


def test_a_part_of_a_form_does_not_ask_for_an_undeclared_required_name():
    schema = {"type": "object", "properties": {"size": {"type": "string"}}, "required": ["sizes"]}
    assert form_shape_errors(_form(schema), {"size": "m"}, fields=["size"]) == []
    assert form_shape_errors(_form(schema), {"size": "m"}, partial=True) == []


_DRAFT = "http://json-schema.org/{}/schema#".format


def test_a_draft_03_field_required_through_a_root_extends_is_demanded():
    text = {"type": "string"}
    schema = {
        "$schema": _DRAFT("draft-03"),
        "type": "object",
        "properties": {"a": text},
        "extends": {"properties": {"a": {**text, "required": True}}},
    }
    assert _kinds(form_shape_errors(_form(schema), {})) == {
        "a": (FormShapeKind.REQUIRED, {}, shape_sentence(FormShapeKind.REQUIRED, {}))
    }
    assert form_shape_errors(_form(schema), {}, partial=True) == []
    assert form_shape_errors(_form(schema), {"a": "x"}) == []


def test_an_answer_is_judged_by_the_version_the_form_names():
    schema = {
        "type": "object",
        "properties": {"card": {"type": "string"}, "holder": {"type": "string"}},
        "dependencies": {"card": ["holder"]},
    }
    old = _form({**schema, "$schema": _DRAFT("draft-07")})
    assert [fault.validator for fault in scan_form_shapes(old, {"card": "1"}).unowned_faults] == ["dependencies"]
    assert scan_form_shapes(old, {"card": "1", "holder": "a"}).unowned_faults == []
    assert scan_form_shapes(_form(schema), {"card": "1"}).unowned_faults == []


def test_a_draft_03_field_required_on_its_own_property_is_demanded_when_shown():
    schema = {
        "$schema": _DRAFT("draft-03"),
        "type": "object",
        "properties": {
            "mode": {"type": "string", "required": True},
            "email": {"type": "string", "required": True, "visibleWhen": {"field": "mode", "equals": "mail"}},
        },
    }
    assert [(error.field, error.kind) for error in form_shape_errors(_form(schema), {})] == [
        ("mode", FormShapeKind.REQUIRED)
    ]
    assert form_shape_errors(_form(schema), {}, partial=True) == []
    assert form_shape_errors(_form(schema), {"mode": "none"}) == []
    assert _kinds(form_shape_errors(_form(schema), {"mode": "mail"})).keys() == {"email"}
    assert [(error.field, error.kind) for error in form_shape_errors(_form(schema), {"mode": ""})] == [
        ("mode", FormShapeKind.REQUIRED)
    ]


@pytest.mark.parametrize("offset", ["+02:00", "-02:00"])
def test_a_range_ending_at_the_calendar_s_edge_is_judged(offset: str):
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date-time"},
            "end": {"type": "string", "format": "date-time", "rangeStart": "start", "maxDays": 5},
        },
    }
    late = {"start": f"9999-12-30T10:00:00{offset}", "end": "9999-12-31T23:59:59Z"}
    assert form_shape_errors(_form(schema), late) == []
    early = {"start": f"2026-01-01T00:00:00{offset}", "end": "9999-12-31T23:59:59Z"}
    assert _kinds(form_shape_errors(_form(schema), early)).keys() == {"end"}
    first = {"start": f"0001-01-02T00:00:00{offset}", "end": "0001-01-01T00:00:00Z"}
    assert _kinds(form_shape_errors(_form(schema), first))["end"][:2] == (
        FormShapeKind.RANGE_ORDER,
        {"rangeStart": "start", "by": "date"},
    )


@pytest.mark.parametrize(
    ("dialect", "step"),
    [
        ({}, "multipleOf"),
        ({"$schema": "http://json-schema.org/draft-07/schema#"}, "multipleOf"),
        ({"$schema": "http://json-schema.org/draft-03/schema#"}, "divisibleBy"),
    ],
)
def test_a_decimal_step_is_judged_by_the_number_as_written(dialect: dict[str, str], step: str):
    schema = {**dialect, "type": "object", "properties": {"amount": {"type": "number", step: 0.01}}}
    assert form_shape_errors(_form(schema), {"amount": 19.99}) == []
    assert _kinds(form_shape_errors(_form(schema), {"amount": 19.995})).keys() == {"amount"}


_NAMED = [{"const": "IL", "title": "Israel"}, {"const": "FR", "title": "France"}]
_NAMED_FORMS = {
    "own": {"type": "object", "properties": {"pick": {"type": "string", "oneOf": _NAMED}}},
    "draft-04": {
        "$schema": "http://json-schema.org/draft-04/schema#",
        "type": "object",
        "properties": {"pick": {"type": "string", "oneOf": _NAMED}},
    },
    "by reference": {
        "type": "object",
        "$defs": {"country": {"type": "string", "oneOf": _NAMED}},
        "properties": {"pick": {"$ref": "#/$defs/country"}},
    },
}


@pytest.mark.parametrize("form", list(_NAMED_FORMS))
def test_named_choices_are_judged_by_their_values(form: str):
    question = _form(_NAMED_FORMS[form])
    assert form_shape_errors(question, {"pick": "IL"}) == []
    assert _kinds(form_shape_errors(question, {"pick": "Israel"})) == {
        "pick": (FormShapeKind.ENUM, {}, shape_sentence(FormShapeKind.ENUM, {}))
    }


@pytest.mark.parametrize("form", list(_NAMED_FORMS))
def test_a_sent_list_and_a_reactions_list_replace_the_named_choices(form: str):
    sent = _form(_NAMED_FORMS[form], data={"values": {}, "options": {"pick": [{"value": "DE", "label": "Germany"}]}})
    assert form_shape_errors(sent, {"pick": "DE"}) == []
    assert list(_kinds(form_shape_errors(sent, {"pick": "IL"}))) == ["pick"]
    fed = _form(_NAMED_FORMS[form], reactions={"choices": ["pick"], "submitted": True})
    assert form_shape_errors(fed, {"pick": "DE"}) == []


def test_named_choices_of_a_list_are_judged_by_their_values():
    schema = {
        "type": "object",
        "properties": {"picks": {"type": "array", "items": {"type": "string", "oneOf": _NAMED}}},
    }
    assert form_shape_errors(_form(schema), {"picks": ["IL", "FR"]}) == []
    kind, params, _ = _kinds(form_shape_errors(_form(schema), {"picks": ["IL", "Israel"]}))["picks"]
    assert (kind, params) == (FormShapeKind.ENUM, {})


def test_a_one_of_that_is_a_rule_keeps_its_own_kind():
    schema = {
        "type": "object",
        "properties": {"code": {"type": "string", "oneOf": [{"pattern": "^a"}, {"pattern": "z$"}]}},
    }
    kind, params, _ = _kinds(form_shape_errors(_form(schema), {"code": "az"}))["code"]
    assert (kind, params) == (FormShapeKind.OTHER, {"keyword": "oneOf"})
