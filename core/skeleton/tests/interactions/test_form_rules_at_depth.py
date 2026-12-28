"""Every rule of a form's field holds wherever the field stands: in the form, a group, a row or a list."""

from __future__ import annotations

import datetime
import re
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.interactions import AnswerFormat, AnswerMismatchError, FormShapeKind, QuestionFormat

from tai42_skeleton.interactions.answer_check import FormFieldRefusedError, check_answer
from tai42_skeleton.interactions.form_schema import validate_form_answer_schema
from tai42_skeleton.interactions.form_shapes import form_shape_errors
from tai42_skeleton.interactions.moving_dates import with_dates_written
from tai42_skeleton.operations.interactions import _mismatch_text

_TEXT = {"type": "string"}
_DATE = {"type": "string", "format": "date"}
_TIME = {"type": "string", "format": "time"}
_STAMP = {"type": "string", "format": "date-time"}


def _group(**fields: Any) -> dict[str, Any]:
    return {"type": "object", "properties": fields}


def _rows(item: dict[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": item}


# How ``fields`` stand at a depth, how their values stand in the answer, and the path to them.
_DEPTHS: dict[str, tuple[Any, Any, tuple[str | int, ...]]] = {
    "top": (lambda fields: _group(**fields), lambda values: values, ()),
    "group": (lambda fields: _group(g=_group(**fields)), lambda values: {"g": values}, ("g",)),
    "row": (lambda fields: _group(g=_rows(_group(**fields))), lambda values: {"g": [{}, values]}, ("g", 1)),
    "group in a row": (
        lambda fields: _group(g=_rows(_group(h=_group(**fields)))),
        lambda values: {"g": [{"h": values}]},
        ("g", 0, "h"),
    ),
    "$ref": (
        lambda fields: {**_group(g={"$ref": "#/$defs/G"}), "$defs": {"G": _group(**fields)}},
        lambda values: {"g": values},
        ("g",),
    ),
    "allOf": (lambda fields: _group(g={"allOf": [_group(**fields)]}), lambda values: {"g": values}, ("g",)),
    "optional": (
        lambda fields: _group(g={"anyOf": [_group(**fields), {"type": "null"}]}),
        lambda values: {"g": values},
        ("g",),
    ),
    "map": (
        lambda fields: _group(g={"type": "object", "additionalProperties": _group(**fields)}),
        lambda values: {"g": {"x": values}},
        ("g", "x"),
    ),
    "pattern": (
        lambda fields: _group(g={"type": "object", "patternProperties": {"^x": _group(**fields)}}),
        lambda values: {"g": {"x": values}},
        ("g", "x"),
    ),
    "by place": (
        lambda fields: _group(g={"type": "array", "prefixItems": [_TEXT, _group(**fields)]}),
        lambda values: {"g": ["a", values]},
        ("g", 1),
    ),
}

_LIMITS = {
    **_DATE,
    "minDate": "2027-01-04",
    "maxDate": "2027-01-27",
    "unavailableDates": [{"from": "2027-01-07", "to": "2027-01-09"}, "2027-01-11", "wednesday"],
}
_STAY = {"from": _DATE, "to": {**_DATE, "rangeStart": "from", "minDays": 2, "maxDays": 4}}
_TIMED = {
    "from": _DATE,
    "to": {**_DATE, "rangeStart": "from"},
    "start": {**_TIME, "timeOf": "from"},
    "end": {**_TIME, "timeOf": "to"},
}
_STAMPS = {"from": _STAMP, "to": {**_STAMP, "rangeStart": "from"}}

# The fields, their values, and what is refused: the field, its kind and its sentence.
_REFUSED: list[tuple[dict[str, Any], dict[str, Any], str, FormShapeKind, str]] = [
    ({"d": _LIMITS}, {"d": "2027-01-01"}, "d", FormShapeKind.MIN_DATE, "Choose a date on or after 2027-01-04"),
    ({"d": _LIMITS}, {"d": "2027-02-01"}, "d", FormShapeKind.MAX_DATE, "Choose a date on or before 2027-01-27"),
    *(
        ({"d": _LIMITS}, {"d": day}, "d", FormShapeKind.DATE_UNAVAILABLE, "That date is unavailable, choose another")
        for day in ("2027-01-08", "2027-01-11", "2027-01-13")
    ),
    (
        {"d": {**_LIMITS, "format": "date-time"}},
        {"d": "2027-01-01T10:00:00Z"},
        "d",
        FormShapeKind.MIN_DATE,
        "Choose a date on or after 2027-01-04",
    ),
    (
        _STAY,
        {"from": "2027-01-05", "to": "2027-01-04"},
        "to",
        FormShapeKind.RANGE_ORDER,
        "The end date must be on or after the start date",
    ),
    *(
        (
            _STAY,
            {"from": "2027-01-05", "to": last},
            "to",
            FormShapeKind.RANGE_SPAN,
            "Choose between 2 and 4 days",
        )
        for last in ("2027-01-05", "2027-01-10")
    ),
    (
        _TIMED,
        {"from": "2027-01-05", "to": "2027-01-05", "start": "10:00", "end": "09:30"},
        "end",
        FormShapeKind.RANGE_ORDER,
        "The end time must be on or after the start time",
    ),
    (
        _STAMPS,
        {"from": "2027-01-05T10:00:00Z", "to": "2027-01-05T09:00:00Z"},
        "to",
        FormShapeKind.RANGE_ORDER,
        "The end time must be on or after the start time",
    ),
]
_TAKEN: list[tuple[dict[str, Any], dict[str, Any]]] = [
    ({"d": _LIMITS}, {"d": "2027-01-05"}),
    (_STAY, {"from": "2027-01-05", "to": "2027-01-06"}),
    (_TIMED, {"from": "2027-01-05", "to": "2027-01-05", "start": "09:00", "end": "09:30"}),
    (
        _STAMPS,
        {"from": "2027-01-05T10:00:00Z", "to": "2027-01-05T10:00:00+01:00", "x": 1} | {"to": "2027-01-05T11:00:00Z"},
    ),
]


def _question(schema: dict[str, Any], **sent: Any) -> QuestionFormat:
    return QuestionFormat(answer_format=AnswerFormat.FORM, format_payload={"schema": schema, **sent})


@pytest.mark.parametrize("depth", list(_DEPTHS))
@pytest.mark.parametrize(("fields", "values", "name", "kind", "sentence"), _REFUSED)
def test_a_date_that_breaks_its_field_is_refused(
    depth: str, fields: dict[str, Any], values: dict[str, Any], name: str, kind: FormShapeKind, sentence: str
) -> None:
    form, answer, path = _DEPTHS[depth]
    question = _question(form(fields))
    with pytest.raises(FormFieldRefusedError, match=f"^{re.escape(sentence)}$") as refused:
        check_answer(question, answer(values))
    place = (*path, name)
    assert refused.value.place == place
    assert refused.value.field == place[0]
    assert [(error.field, error.kind) for error in form_shape_errors(question, answer(values))] == [(place[0], kind)]


@pytest.mark.parametrize("depth", list(_DEPTHS))
@pytest.mark.parametrize(("fields", "values"), _TAKEN)
def test_a_date_its_field_takes_is_taken(depth: str, fields: dict[str, Any], values: dict[str, Any]) -> None:
    form, answer, _ = _DEPTHS[depth]
    schema = form(fields)
    validate_form_answer_schema(schema)
    assert check_answer(_question(schema), answer(values)) == answer(values)


def test_the_dates_of_a_list_are_judged() -> None:
    for item in (_LIMITS, {"$ref": "#/$defs/D"}, {"allOf": [_LIMITS]}, {"anyOf": [_LIMITS, {"type": "null"}]}):
        question = _question({**_group(days=_rows(item)), "$defs": {"D": _LIMITS}})
        assert check_answer(question, {"days": ["2027-01-05"]}) == {"days": ["2027-01-05"]}
        with pytest.raises(FormFieldRefusedError, match="on or after 2027-01-04") as refused:
            check_answer(question, {"days": ["2027-01-05", "2027-01-01"]})
        assert refused.value.place == ("days", 1)


def test_a_date_of_the_form_itself_is_judged_through_what_it_refers_to() -> None:
    for prop in ({"$ref": "#/$defs/D"}, {"allOf": [_LIMITS]}, {"allOf": [_DATE, {"minDate": "2027-01-04"}]}):
        question = _question({**_group(d=prop), "$defs": {"D": _LIMITS}})
        with pytest.raises(AnswerMismatchError, match="on or after 2027-01-04"):
            check_answer(question, {"d": "2027-01-01"})


def test_a_date_that_may_be_a_text_breaks_no_limit() -> None:
    question = _question(_group(g=_group(d={"anyOf": [_LIMITS, _TEXT]})))
    assert check_answer(question, {"g": {"d": "2027-01-01"}}) == {"g": {"d": "2027-01-01"}}


def test_the_limits_of_the_shape_a_group_has_are_judged() -> None:
    shapes = [_group(kind={"const": "a"}, d=_LIMITS), _group(kind={"const": "b"}, d=_DATE)]
    question = _question(_group(g={"oneOf": shapes}))
    assert check_answer(question, {"g": {"kind": "b", "d": "2027-01-01"}}) == {"g": {"kind": "b", "d": "2027-01-01"}}
    with pytest.raises(AnswerMismatchError, match="on or after"):
        check_answer(question, {"g": {"kind": "a", "d": "2027-01-01"}})


@pytest.mark.parametrize("depth", list(_DEPTHS))
def test_a_moving_date_and_a_closed_period_are_written(depth: str) -> None:
    form, _, _ = _DEPTHS[depth]
    today = datetime.datetime.now(datetime.UTC).date()
    moving = {**_DATE, "minDate": "today", "maxDate": "today+7"}
    written = with_dates_written(form({"d": {**moving, "unavailableDates": _LIMITS["unavailableDates"]}}), None)
    plain = {
        **_DATE,
        "minDate": today.isoformat(),
        "maxDate": (today + datetime.timedelta(days=7)).isoformat(),
        "unavailableDates": ["2027-01-07", "2027-01-08", "2027-01-09", "2027-01-11", "wednesday"],
    }
    assert written == form({"d": plain})
    assert with_dates_written(written, None) is written


# The fields of a form no person could answer or a surface could keep, and what its refusal says.
_NONSENSE: list[tuple[dict[str, Any], str]] = [
    ({"d": {**_DATE, "minDate": "soon"}}, "'d' minDate must be a YYYY-MM-DD date"),
    ({"d": {**_DATE, "minDate": "2027-02-01", "maxDate": "2027-01-01"}}, "'d' has maxDate '2027-01-01' before"),
    ({"d": {**_DATE, "unavailableDates": ["someday"]}}, "'d' unavailableDates entries must be"),
    ({"d": {**_TEXT, "minDate": "2027-02-01"}}, "'d' carries date constraints ['minDate'] but is not a date"),
    (
        {"d": {"anyOf": [_DATE, {"type": "null"}], "minDate": "2027-02-01"}},
        "'d' carries date constraints ['minDate'] but is not a date",
    ),
    ({"to": {**_DATE, "rangeStart": "from"}}, "'to' rangeStart names undeclared property 'from'"),
    ({"from": _TEXT, "to": {**_DATE, "rangeStart": "from"}}, "'to' rangeStart names non-date property 'from'"),
    ({"d": {**_DATE, "minDays": 2}}, "'d' carries minDays but declares no rangeStart"),
    ({"at": {**_TIME, "timeOf": "d"}, "d": _DATE}, "'at' timeOf names 'd', which is not an end of a date range"),
    ({"n": {"type": "integer", "minimum": 5, "maximum": 3}}, "'n' has bounds no whole number can meet"),
    ({"t": {**_TEXT, "minLength": 5, "maxLength": 3}}, "'t' has minLength 5 above maxLength 3"),
    ({"l": {**_rows(_TEXT), "minItems": 5, "maxItems": 3}}, "'l' has minItems 5 above maxItems 3"),
    ({"l": {**_rows(_TEXT), "enum": ["a"]}}, "'l' is an array with an enum of its own that holds no list"),
    (
        {"t": {**_TEXT, "visibleWhen": {"field": "gone", "equals": 1}}},
        "'t' visibleWhen names undeclared property 'gone'",
    ),
    ({"t": {**_TEXT, "visibleWhen": {"field": "k", "in": "a"}}, "k": _TEXT}, "'t' visibleWhen 'in' must be a list"),
    ({"__proto__": _TEXT}, "'__proto__' is not an allowed name"),
]


@pytest.mark.parametrize("depth", list(_DEPTHS))
@pytest.mark.parametrize(("fields", "said"), _NONSENSE)
def test_a_form_whose_field_makes_no_sense_is_refused(depth: str, fields: dict[str, Any], said: str) -> None:
    form, _, _ = _DEPTHS[depth]
    with pytest.raises(ValueError, match=re.escape(said)):
        validate_form_answer_schema(form(fields))


def test_a_condition_and_a_range_read_the_fields_of_their_own_group() -> None:
    inside = _group(note={**_TEXT, "visibleWhen": {"field": "k", "equals": "a"}})
    with pytest.raises(ValueError, match="'note' visibleWhen names undeclared property 'k'"):
        validate_form_answer_schema(_group(k=_TEXT, g=inside))
    split = {"allOf": [_group(k=_TEXT, **{"from": _DATE}), _group(to=_STAY["to"], **inside["properties"])]}
    validate_form_answer_schema(_group(g=split))
    with pytest.raises(AnswerMismatchError, match="Choose between 2 and 4 days"):
        check_answer(_question(_group(g=split)), {"g": {"from": "2027-01-05", "to": "2027-01-05"}})


def test_the_bounds_of_two_shapes_are_not_read_as_one() -> None:
    shapes = [{**_TEXT, "minLength": 5}, {**_TEXT, "maxLength": 3}]
    validate_form_answer_schema(_group(g=_group(t={"anyOf": shapes})))


def test_a_list_a_reaction_feeds_is_the_forms_own() -> None:
    own = {**_rows(_TEXT), "enum": ["a"]}
    validate_form_answer_schema(_group(pick=own), reaction_choices=["pick"])
    with pytest.raises(ValueError, match="'pick' is an array with an enum of its own"):
        validate_form_answer_schema(_group(g=_group(pick=own)), reaction_choices=["pick"])


@pytest.mark.parametrize("depth", list(_DEPTHS))
def test_what_its_group_hides_leaves_the_answer(depth: str) -> None:
    form, answer, _ = _DEPTHS[depth]
    hidden = {**_LIMITS, "visibleWhen": {"field": "k", "equals": "a"}}
    question = _question(form({"k": _TEXT, "d": hidden, "n": _TEXT}))
    assert check_answer(question, answer({"k": "b", "d": "2027-01-01", "n": "x"})) == answer({"k": "b", "n": "x"})
    assert check_answer(question, answer({"k": "a", "d": "2027-01-05"})) == answer({"k": "a", "d": "2027-01-05"})
    with pytest.raises(AnswerMismatchError, match="on or after"):
        check_answer(question, answer({"k": "a", "d": "2027-01-01"}))


# ``prefixItems`` and ``$defs`` are no keywords of that version.
@pytest.mark.parametrize("depth", [depth for depth in _DEPTHS if depth not in ("by place", "$ref")])
def test_named_choices_are_judged_by_their_values_in_a_version_without_const(depth: str) -> None:
    form, answer, _ = _DEPTHS[depth]
    pick = {**_TEXT, "oneOf": [{"const": "a", "title": "A"}, {"const": "b", "title": "B"}]}
    question = _question({"$schema": "http://json-schema.org/draft-04/schema#", **form({"p": pick})})
    assert check_answer(question, answer({"p": "a"})) == answer({"p": "a"})
    with pytest.raises(AnswerMismatchError):
        check_answer(question, answer({"p": "c"}))


def _said(schema: dict[str, Any], answer: dict[str, Any]) -> str:
    with pytest.raises(AnswerMismatchError) as refused:
        check_answer(_question(schema), answer)
    request = SimpleNamespace(answer_format=AnswerFormat.FORM, format_payload={"schema": schema})
    return _mismatch_text(refused.value, cast("Any", request))


@pytest.mark.parametrize("depth", list(_DEPTHS))
def test_a_refusal_is_led_by_the_label_of_the_field_itself(depth: str) -> None:
    form, answer, _ = _DEPTHS[depth]
    sentence = "Choose a date on or after 2027-01-04"
    assert _said(form({"d": {**_LIMITS, "title": "Day"}}), answer({"d": "2027-01-01"})) == f"Day: {sentence}"
    assert _said(form({"d": _LIMITS}), answer({"d": "2027-01-01"})) == f"d: {sentence}"
    if depth != "optional":
        mail = {**_TEXT, "format": "email", "title": "Mail"}
        assert _said(form({"m": mail}), answer({"m": "x"})).startswith("Mail: ")


def test_a_missing_field_of_a_group_is_named_and_a_list_leads_for_its_items() -> None:
    group = {**_group(n={**_TEXT, "title": "Name"}, k=_TEXT), "required": ["n"], "title": "Details"}
    assert _said(_group(g=group), {"g": {"k": "x"}}) == "Name: Not an accepted value"
    days = {**_rows(_LIMITS), "title": "Days"}
    assert _said(_group(g=_group(days=days)), {"g": {"days": ["2027-01-01"]}}).startswith("Days: ")
