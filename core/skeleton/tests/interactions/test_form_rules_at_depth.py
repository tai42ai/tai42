"""Every rule of a form's field holds wherever the field stands: in the form, a group, a row or a list."""

from __future__ import annotations

import asyncio
import datetime
import re
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.interactions import AnswerFormat, AnswerMismatchError, FormShapeKind, QuestionFormat
from tai42_kit.interactions.form_fields import FormShapes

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


def _said(schema: dict[str, Any], answer: dict[str, Any], **sent: Any) -> str:
    with pytest.raises(AnswerMismatchError) as refused:
        check_answer(_question(schema), answer)
    request = SimpleNamespace(channel=None, answer_format=AnswerFormat.FORM, format_payload={"schema": schema, **sent})
    return asyncio.run(_mismatch_text(refused.value, cast("Any", request)))


@pytest.mark.parametrize("depth", list(_DEPTHS))
def test_a_refusal_is_led_by_the_label_of_the_field_itself(depth: str) -> None:
    form, answer, _ = _DEPTHS[depth]
    row = {"row": "Item 2, ", "group in a row": "Item 1, ", "by place": "Item 2, "}.get(depth, "")
    sentence = "Choose a date on or after 2027-01-04"
    assert _said(form({"d": {**_LIMITS, "title": "Day"}}), answer({"d": "2027-01-01"})) == f"{row}Day: {sentence}"
    assert _said(form({"d": _LIMITS}), answer({"d": "2027-01-01"})) == f"{row}d: {sentence}"
    mail = {**_TEXT, "format": "email", "title": "Mail"}
    assert _said(form({"m": mail}), answer({"m": "x"})) == f"{row}Mail: Enter a valid email address"


def test_a_missing_field_of_a_group_is_named_and_a_list_leads_for_its_items() -> None:
    group = {**_group(n={**_TEXT, "title": "Name"}, k=_TEXT), "required": ["n"], "title": "Details"}
    assert _said(_group(g=group), {"g": {"k": "x"}}) == "Name: This field is required"
    days = {**_rows(_LIMITS), "title": "Days"}
    assert _said(_group(g=_group(days=days)), {"g": {"days": ["2027-01-05", "2027-01-01"]}}).startswith(
        "Item 2, Days: "
    )


_LIMITED = {**_DATE, "minDate": "2027-01-04", "title": "Day"}


@pytest.mark.parametrize(
    "form",
    [
        {"type": "object", "allOf": [_group(d=_LIMITED)]},
        {"$ref": "#/$defs/F", "$defs": {"F": _group(d=_LIMITED)}},
        {"type": "object", "oneOf": [_group(d=_LIMITED), {**_group(d=_LIMITED), "required": ["x"]}]},
    ],
)
def test_a_field_the_form_joins_is_its_own(form: dict[str, Any]) -> None:
    assert _said(form, {"d": "2027-01-01"}) == "Day: Choose a date on or after 2027-01-04"
    assert [error.field for error in form_shape_errors(_question(form), {"d": "2027-01-01"})] == ["d"]
    if "oneOf" not in form:
        assert _said(form, {"d": "soon"}).startswith("Day: ")


def test_a_field_the_form_joins_is_demanded_and_hidden_as_its_own() -> None:
    joined = {**_group(k=_TEXT, d={**_LIMITED, "visibleWhen": {"field": "k", "equals": "a"}}), "required": ["d"]}
    form = {"type": "object", "allOf": [joined]}
    assert check_answer(_question(form), {"k": "b", "d": "2027-01-01"}) == {"k": "b"}
    assert _said(form, {"k": "a"}) == "Day: This field is required"


def test_a_refusal_is_led_by_the_title_of_the_shape_the_value_has() -> None:
    def shape(kind: str, title: str) -> dict[str, Any]:
        return _group(kind={"const": kind}, d={**_LIMITED, "title": title})

    form = _group(g={"oneOf": [shape("a", "Start"), shape("b", "End")]})
    assert _said(form, {"g": {"kind": "a", "d": "2027-01-01"}}).startswith("Start: ")
    assert _said(form, {"g": {"kind": "b", "d": "2027-01-01"}}).startswith("End: ")
    open_form = _group(g={"anyOf": [shape("a", "Start"), shape("b", "End")]})
    assert _said(open_form, {"g": {"d": "2027-01-01"}}).startswith("d: ")


@pytest.mark.parametrize("rule", [_TIME, _LIMITED, {**_TEXT, "visibleWhen": {"field": "k", "equals": "a"}}])
def test_a_pattern_that_is_none_is_refused_by_the_rules_of_the_schema(rule: dict[str, Any]) -> None:
    group = {**_group(k=_TEXT, x=rule), "patternProperties": {"[": _TEXT}}
    with pytest.raises(ValueError, match="breaks the JSON Schema rules"):
        validate_form_answer_schema(with_dates_written(_group(g=group), None))
    with pytest.raises(AnswerMismatchError, match="breaks the JSON Schema rules"):
        check_answer(_question(_group(g=group)), {"g": {"k": "a"}})


def _either(*shapes: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": list(shapes)}


def test_the_work_grows_with_the_shapes_of_a_group_not_with_their_combinations(monkeypatch: pytest.MonkeyPatch) -> None:
    read: list[int] = []
    joined = FormShapes._joined

    def counted(self: FormShapes, nodes: list[dict[str, Any]]) -> Any:
        read.append(1)
        return joined(self, nodes)

    monkeypatch.setattr(FormShapes, "_joined", counted)

    def reads_of(count: int) -> int:
        names = [f"f{place}" for place in range(count)]
        rules = [_either(_group(**{name: _LIMITED}), _group(**{name: {"maxLength": 30}})) for name in names]
        form = _group(g={**_group(**dict.fromkeys(names, _DATE)), "allOf": rules})
        read.clear()
        validate_form_answer_schema(form)
        check_answer(_question(form), {"g": dict.fromkeys(names, "2027-01-05")})
        return len(read)

    assert reads_of(16) < 5 * reads_of(8)


def test_a_form_no_rule_reads_is_not_walked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(FormShapes, "positions", None)
    pick = {**_TEXT, "enum": ["a", "b"]}
    validate_form_answer_schema(_group(g=_group(t={**_TEXT, "maxLength": 3}, p=pick, n={"type": "integer"})))


def test_the_choices_of_one_group_are_read_beside_each_other() -> None:
    end = {**_DATE, "rangeStart": "a", "minDays": 1, "maxDays": 3}
    first = _either({**_group(a=_DATE), "required": ["a"]}, {**_group(x=_TEXT), "required": ["x"]})
    second = _either({**_group(b=end), "required": ["b"]}, {**_group(y=_TEXT), "required": ["y"]})
    form = _group(g={"type": "object", "allOf": [first, second]})
    validate_form_answer_schema(form)
    taken = {"g": {"a": "2027-01-01", "b": "2027-01-02"}}
    assert check_answer(_question(form), taken) == taken
    with pytest.raises(AnswerMismatchError, match="Choose between 1 and 3 days"):
        check_answer(_question(form), {"g": {"a": "2027-01-01", "b": "2027-01-09"}})


def test_the_format_another_choice_of_the_group_states_is_the_fields_too() -> None:
    split = [
        _either({**_group(d=_DATE), "required": ["d"]}, {"required": ["x"]}),
        _either({**_group(d={"minDate": "2027-01-04"}), "required": ["d"]}, {"required": ["y"]}),
    ]
    form = _group(g={"type": "object", "allOf": split})
    validate_form_answer_schema(form)
    with pytest.raises(AnswerMismatchError, match="on or after 2027-01-04"):
        check_answer(_question(form), {"g": {"d": "2027-01-01"}})


def test_a_choice_inside_a_shape_is_read_with_that_shape() -> None:
    inner = _either(_group(b={**_DATE, "rangeStart": "a"}), _group(c=_TEXT))
    outer = _either({**_group(a=_DATE), "allOf": [inner], "required": ["a"]}, {**_group(z=_TEXT), "required": ["z"]})
    form = _group(g=outer)
    validate_form_answer_schema(form)
    assert check_answer(_question(form), {"g": {"a": "2027-01-01", "b": "2027-01-02"}})
    nonsense = _either(_group(b={**_DATE, "rangeStart": "gone"}), _group(c=_TEXT))
    with pytest.raises(ValueError, match="'b' rangeStart names undeclared property 'gone'"):
        validate_form_answer_schema(_group(g=_either({**_group(a=_DATE), "allOf": [nonsense]}, _group(z=_TEXT))))


@pytest.mark.parametrize("referred", [False, True])
@pytest.mark.parametrize("rows", [False, True])
def test_a_group_that_may_be_null_is_refused_for_what_is_wrong_in_it(referred: bool, rows: bool) -> None:
    size = {"type": "integer", "maximum": 5, "title": "Size"}
    fields = _group(
        n={**_TEXT, "title": "Name"}, p=size, k=_TEXT, h={**_TEXT, "visibleWhen": {"field": "k", "equals": "a"}}
    )
    group = {**fields, "required": ["h", "n"], "title": "Group"}
    held = {"$ref": "#/$defs/G"} if referred else group
    optional = _either(held, {"type": "null"})
    form = {**_group(g=_rows(optional) if rows else optional), "$defs": {"G": group}}

    def answer(value: Any) -> dict[str, Any]:
        return {"g": [value] if rows else value}

    row = "Item 1, " if rows else ""
    assert _said(form, answer({"n": "x", "p": 7})) == f"{row}Size: Enter a number of at most 5"
    assert _said(form, answer({"p": 1})) == f"{row}Name: This field is required"
    assert check_answer(_question(form), answer({"n": "x", "p": 1})) == answer({"n": "x", "p": 1})
    if not rows:
        assert _said(form, answer("text")) == "Group: Not an accepted value"


def test_a_group_left_open_is_refused_by_its_own_title() -> None:
    shapes = [{**_group(kind={"const": kind}, n={"type": "integer"}), "title": "Group"} for kind in "ab"]
    form = _group(g={"oneOf": shapes})
    assert _said(form, {"g": {"kind": "a", "n": "x"}}) == "Group: Not an accepted value"


def test_a_field_missing_in_a_group_leaves_the_group_given() -> None:
    form = _group(g={**_group(n=_TEXT, k=_TEXT), "required": ["n"]})
    (error,) = form_shape_errors(_question(form), {"g": {"k": "x"}})
    assert (error.field, error.kind, error.message) == ("g", FormShapeKind.OTHER, "This field is required")


@pytest.mark.parametrize(
    ("ways", "answers"),
    [
        (({**_TEXT, "enum": ["a", "b"]}, _rows(_TEXT)), ["a", ["x"]]),
        ((_LIMITED, {"type": "integer"}), ["2027-01-05", 3]),
        (({**_TEXT, "minLength": 9}, {**_TEXT, "maxLength": 3}), ["abc", "abcdefghijk"]),
    ],
)
def test_a_field_another_names_is_read_as_one_shape_states_it(ways: Any, answers: list[Any]) -> None:
    naming = _either(_group(y={**_TEXT, "visibleWhen": {"field": "x", "notEmpty": True}}), _group(z=_TEXT))
    form = _group(g={"type": "object", "allOf": [naming, _either(*(_group(x=way) for way in ways))]})
    validate_form_answer_schema(form)
    for value in answers:
        assert check_answer(_question(form), {"g": {"x": value, "y": "1"}}) == {"g": {"x": value, "y": "1"}}
    shapes = [_group(x=way) for way in ways] + [
        _group(k=_TEXT, y={**_TEXT, "visibleWhen": {"field": "k", "equals": "a"}})
    ]
    validate_form_answer_schema(_group(g={"oneOf": shapes}))


def test_a_refusal_names_each_row_it_stands_in_outer_first() -> None:
    rows = _rows(_group(d=_LIMITED))
    wrong = [{}, {"d": "2027-01-01"}]
    sentence = "Day: Choose a date on or after 2027-01-04"
    assert _said(_group(g=_rows(_group(r=rows))), {"g": [{}, {}, {"r": wrong}]}) == f"Item 3, Item 2, {sentence}"
    assert _said(_group(g=_group(r=rows)), {"g": {"r": wrong}}) == f"Item 2, {sentence}"
    texts = {**_rows({**_TEXT, "maxLength": 3}), "title": "Names"}
    assert _said(_group(g=texts), {"g": ["a", "", "long"]}) == "Item 3, Names: Enter at most 3 characters"


def test_a_row_is_called_by_the_callers_own_word_for_it() -> None:
    rows = _rows(_group(d=_LIMITED, r=_rows(_group(d=_LIMITED))))
    wrong = {"d": "2027-01-01"}
    sentence = "Day: Choose a date on or after 2027-01-04"

    def said(form: dict[str, Any], answer: dict[str, Any], name: str) -> str:
        return _said(form, answer, wording={"form": {"fields": {name: {"item_label": "Entry {n}"}}}})

    assert said(_group(g=rows), {"g": [{}, wrong]}, "g") == f"Entry 2, {sentence}"
    assert said(_group(g=rows), {"g": [{"r": [wrong]}]}, "g") == f"Entry 1, Item 1, {sentence}"
    assert said(_group(g=_group(r=rows)), {"g": {"r": [wrong]}}, "r") == f"Item 1, {sentence}"


def test_of_two_wrong_rows_the_first_is_named() -> None:
    mail = {**_TEXT, "format": "email", "title": "Mail"}
    form = _group(g=_rows(_group(m=mail, d=_LIMITED)))
    early, wrong = {"d": "2027-01-01"}, {"m": "x"}
    assert _said(form, {"g": [{}, early, wrong]}) == "Item 2, Day: Choose a date on or after 2027-01-04"
    assert _said(form, {"g": [{}, wrong, early]}) == "Item 2, Mail: Enter a valid email address"
    assert _said(form, {"g": [{**early, **wrong}]}) == "Item 1, Mail: Enter a valid email address"


def test_a_shape_that_hides_a_field_finds_nothing_wrong_with_it() -> None:
    def asked_when(equals: str) -> dict[str, Any]:
        return {**_LIMITED, "visibleWhen": {"field": "k", "equals": equals}}

    early = {"g": {"d": "2027-01-01"}}
    open_shapes = _either(_group(k=_TEXT, d=asked_when("y")), _group(k=_TEXT, d=_LIMITED))
    assert check_answer(_question(_group(g=open_shapes)), early) is not None
    # The condition holds, and the field it reads is hidden itself.
    hidden = {**_TEXT, "visibleWhen": {"field": "z", "equals": "1"}}
    held = _either(_group(k=hidden, d=asked_when("y")), _group(k=hidden, d=_LIMITED))
    assert check_answer(_question(_group(g=held)), {"g": {"k": "y", **early["g"]}}) == early


def test_a_shape_that_hides_a_field_with_its_controller_in_another_part_finds_nothing_wrong_with_it() -> None:
    controller = _group(z=_TEXT, k={**_TEXT, "visibleWhen": {"field": "z", "equals": "1"}})
    shown = {**_LIMITED, "visibleWhen": {"field": "k", "equals": "y"}}
    form = _question(_group(g={"allOf": [controller], **_either(_group(d=shown), _group(d=_LIMITED))}))
    early = {"d": "2027-01-01"}
    assert check_answer(form, {"g": {"k": "y", **early}}) == {"g": early}
    with pytest.raises(AnswerMismatchError, match="on or after 2027-01-04"):
        check_answer(form, {"g": {"z": "1", "k": "y", **early}})


# Where a choice of two shapes stands whose first demands a field ``a`` that its condition hides.
_ONLY_FOR_X = {**_TEXT, "visibleWhen": {"field": "k", "equals": "x"}}


def _choosing(where: str, first: dict[str, Any], second: dict[str, Any], *, demanded: bool = True) -> dict[str, Any]:
    demands = {"required": ["a"]} if demanded else {}
    asking, other = {**_group(k=_TEXT, a=_ONLY_FOR_X, **first), **demands}, _group(k=_TEXT, **second)
    if where == "beside":
        shapes = [{**_group(**first), **demands}, _group(**second)]
        return _group(g={**_group(k=_TEXT, a=_ONLY_FOR_X), "anyOf": shapes})
    if where == "root":
        return {"type": "object", "properties": {"k": _TEXT}, "anyOf": [asking, other]}
    chosen = {"oneOf" if where == "oneOf" else "anyOf": [asking, other]}
    return _group(g=_rows(chosen) if where == "row" else chosen)


def _chosen(where: str, values: dict[str, Any]) -> dict[str, Any]:
    return values if where == "root" else {"g": [values] if where == "row" else values}


_WHERE = ["anyOf", "oneOf", "root", "row", "beside"]
_FROM_10 = {**_DATE, "minDate": "2027-01-10"}
_FROM_20 = {**_DATE, "minDate": "2027-01-20"}
_UNTIL_10 = {**_DATE, "maxDate": "2027-01-10"}
_ONE_DAY = {"from": "2027-01-15", "to": "2027-01-15", "start": "10:00", "end": "09:00"}

# The fields of the first shape, those of the second, and values that only the second's rule refuses.
_REFUSED_BY_THE_SECOND = [
    pytest.param({"b": _FROM_10}, {"b": _FROM_20}, {"b": "2027-01-15"}, id="limit"),
    pytest.param({"b": _DATE}, {"b": {**_DATE, "unavailableDates": ["friday"]}}, {"b": "2027-01-15"}, id="closed day"),
    pytest.param(
        {"from": _DATE, "to": _DATE},
        {"from": _DATE, "to": {**_DATE, "rangeStart": "from", "maxDays": 2}},
        {"from": "2027-01-10", "to": "2027-01-15"},
        id="range",
    ),
    pytest.param({"from": _DATE, "to": _DATE, "start": _TIME, "end": _TIME}, _TIMED, _ONE_DAY, id="times"),
    pytest.param({"b": {**_TEXT, "maxLength": 5}}, {"b": {**_TEXT, "maxLength": 3}}, {"b": "abcd"}, id="length"),
]


@pytest.mark.parametrize("where", _WHERE)
@pytest.mark.parametrize(("first", "second", "values"), _REFUSED_BY_THE_SECOND)
def test_a_shape_that_lacks_only_a_field_it_hides_takes_the_value(
    where: str, first: dict[str, Any], second: dict[str, Any], values: dict[str, Any]
) -> None:
    answer = _chosen(where, {"k": "y", **values})
    assert check_answer(_question(_choosing(where, first, second)), answer) == answer


@pytest.mark.parametrize("where", _WHERE)
@pytest.mark.parametrize(("first", "second", "values"), _REFUSED_BY_THE_SECOND)
def test_a_shape_that_lacks_a_field_it_shows_does_not_take_the_value(
    where: str, first: dict[str, Any], second: dict[str, Any], values: dict[str, Any]
) -> None:
    with pytest.raises(AnswerMismatchError):
        check_answer(_question(_choosing(where, first, second)), _chosen(where, {"k": "x", **values}))


@pytest.mark.parametrize("where", _WHERE)
def test_a_date_no_shape_takes_is_refused_and_one_that_a_shape_takes_is_taken(where: str) -> None:
    form = _choosing(where, {"b": _FROM_10}, {"b": _FROM_20})
    with pytest.raises(AnswerMismatchError):
        check_answer(_question(form), _chosen(where, {"k": "y", "b": "2027-01-05"}))
    loose = _choosing(where, {"b": _FROM_10}, {"b": _FROM_20}, demanded=False)
    answer = _chosen(where, {"k": "y", "b": "2027-01-15"})
    if where == "oneOf":
        # Two shapes of a ``oneOf`` that hold for one value refuse it, whatever their dates say.
        with pytest.raises(AnswerMismatchError):
            check_answer(_question(loose), answer)
    else:
        assert check_answer(_question(loose), answer) == answer


@pytest.mark.parametrize("where", _WHERE)
def test_a_const_tells_the_shape_whose_limit_counts(where: str) -> None:
    form = _choosing(where, {"t": {"const": "one"}, "b": _FROM_10}, {"t": {"const": "two"}, "b": _FROM_20})
    answer = _chosen(where, {"k": "y", "t": "one", "b": "2027-01-15"})
    assert check_answer(_question(form), answer) == answer
    with pytest.raises(AnswerMismatchError, match="on or after 2027-01-20"):
        check_answer(_question(form), _chosen(where, {"k": "y", "t": "two", "b": "2027-01-15"}))


@pytest.mark.parametrize("where", _WHERE)
def test_a_field_shown_by_the_shape_that_lacks_only_what_it_hides_stays(where: str) -> None:
    form = _choosing(where, {"c": _TEXT}, {"c": _ONLY_FOR_X})
    answer = _chosen(where, {"k": "y", "c": "1"})
    assert check_answer(_question(form), answer) == answer


@pytest.mark.parametrize("where", ["group", "root", "row"])
def test_a_field_one_choice_hides_is_not_judged_by_another(where: str) -> None:
    # The first choice hides ``a`` or limits ``c`` to a day before the answer's, so ``a`` is hidden.
    hides = _either(_group(a={**_DATE, "visibleWhen": {"field": "k", "equals": "x"}}), _group(c=_UNTIL_10))
    limits = _either(_group(a=_FROM_10), _group(a=_FROM_20))
    starts = _either(*(_group(b={**_DATE, "rangeStart": "a", "maxDays": days}) for days in (2, 3)))
    fields = _group(k=_TEXT, a=_DATE, b=_DATE, c=_DATE)

    def form(other: dict[str, Any]) -> dict[str, Any]:
        group = {**fields, "allOf": [hides, other]}
        return group if where == "root" else _group(g=_rows(group) if where == "row" else group)

    early = {"a": "2027-01-05", "c": "2027-01-12"}
    long = {"a": "2027-01-10", "b": "2027-01-20", "c": "2027-01-12"}
    for other, values in ((limits, early), (starts, long)):
        check_answer(_question(form(other)), _chosen(where, {"k": "y", **values}))
        with pytest.raises(AnswerMismatchError):
            check_answer(_question(form(other)), _chosen(where, {"k": "x", **values}))


@pytest.mark.parametrize("inside", [False, True])
@pytest.mark.parametrize("rows", [False, True])
def test_a_shape_lacks_nothing_where_a_group_inside_it_hides_the_field(rows: bool, inside: bool) -> None:
    fields = _group(k=_TEXT, a=_ONLY_FOR_X)

    def held(group: dict[str, Any]) -> dict[str, Any]:
        return _group(h=_rows(group) if rows else group)

    asking, other = held({**_group(b=_FROM_10), "required": ["a"]}), held(_group(b=_FROM_20))
    if inside:
        form = _group(g=_either({"allOf": [held(fields), asking]}, held(_group(k=_TEXT, b=_FROM_20))))
    else:
        form = _group(g={**held(fields), "anyOf": [asking, other]})

    def answer(values: dict[str, Any]) -> dict[str, Any]:
        return {"g": {"h": [values] if rows else values}}

    right = answer({"k": "y", "b": "2027-01-15"})
    assert check_answer(_question(form), right) == right
    for wrong in ({"k": "y", "b": "2027-01-05"}, {"k": "x", "b": "2027-01-15"}):
        with pytest.raises(AnswerMismatchError):
            check_answer(_question(form), answer(wrong))


def test_a_shape_lacks_nothing_where_a_choice_inside_it_hides_the_field() -> None:
    asking = {**_group(k=_TEXT, a=_ONLY_FOR_X), "required": ["a"]}
    inner = {**_group(b=_FROM_10), "anyOf": [asking, {**_group(z=_TEXT), "required": ["z"]}]}
    answer = {"g": {"k": "y", "b": "2027-01-15"}}
    assert check_answer(_question(_group(g=_either(inner, _group(b=_FROM_20)))), answer) == answer


def test_a_field_whose_condition_reads_a_hidden_field_is_not_lacked() -> None:
    fields = {"m": _TEXT, "k": {**_TEXT, "visibleWhen": {"field": "m", "equals": "1"}}}
    asking = {**_group(**fields, a=_ONLY_FOR_X, b=_FROM_10), "required": ["a"]}
    form = _question(_group(g=_either(asking, _group(**fields, b=_FROM_20))))
    with pytest.raises(AnswerMismatchError):
        check_answer(form, {"g": {"m": "1", "k": "x", "b": "2027-01-15"}})
    for k in ("x", "y"):
        assert check_answer(form, {"g": {"m": "2", "k": k, "b": "2027-01-15"}}) == {"g": {"m": "2", "b": "2027-01-15"}}
