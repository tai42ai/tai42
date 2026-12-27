"""A field left empty that the form's schema demands, wherever the schema says so."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.interactions import AnswerFormat, AnswerMismatchError, FormShapeKind, QuestionFormat

from tai42_skeleton.interactions.answer_check import check_answer
from tai42_skeleton.interactions.form_shapes import form_shape_errors

_TEXT = {"type": "string"}
_LINES = {"type": "array", "items": _TEXT}
_NOTE = {"type": "object", "properties": {"n": _TEXT}}
_DRAFT = "http://json-schema.org/{}/schema#".format


def _object(properties: dict[str, Any], **schema: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties, **schema}


def _question(schema: dict[str, Any]) -> QuestionFormat:
    return QuestionFormat(answer_format=AnswerFormat.FORM, format_payload={"schema": schema})


_IF_X = {"if": {"properties": {"k": {"const": "x"}}, "required": ["k"]}, "then": {"required": ["v"]}}
_DEMANDING = {
    "listed": {"required": ["v"]},
    "a joined part": {"allOf": [{"required": ["v"]}]},
    "a reference": {"$ref": "#/$defs/rule", "$defs": {"rule": {"required": ["v"]}}},
    "a condition": _IF_X,
    "a dependency": {"dependentRequired": {"k": ["v"]}},
    "a dependent schema": {"dependentSchemas": {"k": {"required": ["v"]}}},
    "a draft-07 dependency": {"$schema": _DRAFT("draft-07"), "dependencies": {"k": ["v"]}},
    "a draft-07 dependent schema": {"$schema": _DRAFT("draft-07"), "dependencies": {"k": {"required": ["v"]}}},
    "a draft-03 base": {"$schema": _DRAFT("draft-03"), "extends": {"properties": {"v": {"required": True}}}},
}


@pytest.mark.parametrize("rule", list(_DEMANDING))
@pytest.mark.parametrize(
    ("prop", "empty"), [(_TEXT, ""), (_TEXT, "  "), (_LINES, []), (_LINES, ["", " "]), (_NOTE, {"n": ""})]
)
def test_a_field_demanded_by_any_rule_of_the_form_is_refused_when_left_empty(rule: str, prop: Any, empty: Any) -> None:
    question = _question(_object({"k": _TEXT, "v": prop}, **_DEMANDING[rule]))
    named = not rule.endswith("dependency")
    with pytest.raises(AnswerMismatchError, match="^This field is required$" if named else "'v' is a dep") as refused:
        check_answer(question, {"k": "x", "v": empty})
    assert refused.value.field == ("v" if named else None)
    assert form_shape_errors(question, {"k": "x", "v": empty}, partial=True) == []


@pytest.mark.parametrize("rule", ["a condition", "a dependency", "a dependent schema", "a draft-07 dependent schema"])
def test_a_condition_on_a_field_left_empty_demands_nothing(rule: str) -> None:
    question = _question(_object({"k": _TEXT, "v": _TEXT}, **_DEMANDING[rule]))
    assert check_answer(question, {"k": "", "v": ""}) == {"k": "", "v": ""}


_ADDRESS = _object({"street": _TEXT, "mail": _TEXT})
_STREET = {"required": ["street"]}
_OWN_DIALECT = {"$schema": "https://json-schema.org/draft/2020-12/schema", **_ADDRESS, **_STREET}


@pytest.mark.parametrize(
    "home",
    [
        {"$ref": "#/$defs/a", **_STREET},
        {"allOf": [{"$ref": "#/$defs/a"}, _STREET]},
        {"anyOf": [{"allOf": [{"$ref": "#/$defs/a"}, _STREET]}, {"type": "null"}]},
        {**_ADDRESS, "dependentRequired": {"mail": ["street"]}},
        {"$ref": "#/$defs/own"},
    ],
)
def test_a_demanded_field_left_empty_in_a_filled_object_is_refused(home: dict[str, Any]) -> None:
    question = _question(_object({"home": home}, **{"$defs": {"a": _ADDRESS, "own": _OWN_DIALECT}}))
    with pytest.raises(AnswerMismatchError) as refused:
        check_answer(question, {"home": {"street": "", "mail": "x"}})
    assert refused.value.field == "home"
    unfilled = {"home": {"street": "", "mail": ""}}
    assert check_answer(question, unfilled) == unfilled


def test_a_union_demands_what_the_member_the_answer_takes_demands() -> None:
    def member(kind: str, *required: str) -> dict[str, Any]:
        inner = _object({"street": _TEXT}, required=["street"])
        return _object({"kind": {"const": kind}, "x": _TEXT, "in": inner}, required=["kind", *required])

    question = _question(_object({"p": {"anyOf": [member("a", "x"), member("b")]}}))
    for kept in ({"kind": "b", "x": ""}, {"kind": "b", "in": {"street": ""}}, {"kind": "a", "x": "1"}):
        assert check_answer(question, {"p": kept}) == {"p": kept}
    with pytest.raises(AnswerMismatchError) as refused:
        check_answer(question, {"p": {"kind": "a", "x": ""}})
    assert refused.value.field == "p"


def test_one_of_two_fields_may_be_left_empty_where_either_will_do() -> None:
    either = {"anyOf": [{"required": ["phone"]}, {"required": ["mail"]}]}
    question = _question(_object({"phone": _TEXT, "mail": _TEXT}, **either))
    assert check_answer(question, {"phone": "", "mail": "x"}) == {"phone": "", "mail": "x"}
    with pytest.raises(AnswerMismatchError):
        check_answer(question, {"phone": "", "mail": ""})


def test_a_required_field_the_form_does_not_declare_stands_as_it_came() -> None:
    answer = {"k": "x", "v": ""}
    assert check_answer(_question(_object({"k": _TEXT}, required=["v"], **_IF_X)), answer) == answer


def test_an_object_nothing_is_filled_in_is_refused_where_it_is_demanded() -> None:
    for inner in (_object({"n": _TEXT}, required=["n"]), _NOTE):
        question = _question(_object({"k": _TEXT, "v": inner}, **_IF_X))
        answer = {"k": "x", "v": {"n": ""}}
        assert [error.kind for error in form_shape_errors(question, answer)] == [FormShapeKind.REQUIRED]
        assert form_shape_errors(question, {**answer, "k": "y"}) == []


@pytest.mark.parametrize("demanded", [{}, {"required": ["v"]}])
def test_a_row_with_a_required_field_left_empty_is_refused(demanded: dict[str, Any]) -> None:
    rows = {"type": "array", "items": _object({"n": _TEXT}, required=["n"])}
    question = _question(_object({"v": rows}, **demanded))
    with pytest.raises(AnswerMismatchError) as refused:
        check_answer(question, {"v": [{"n": "a"}, {"n": ""}]})
    assert refused.value.field == "v"


def test_a_blank_among_the_choices_of_one_send_is_an_answer() -> None:
    schema = _object({"v": {"type": "string", "enum": ["a"]}}, required=["v"])
    offered = {"schema": schema, "data": {"values": {}, "options": {"v": [{"value": "", "label": "None"}]}}}
    question = QuestionFormat(answer_format=AnswerFormat.FORM, format_payload=offered)
    assert check_answer(question, {"v": ""}) == {"v": ""}


def test_a_yes_no_and_a_number_are_answers() -> None:
    question = _question(_object({"v": _object({"agree": {"type": "boolean"}}), "n": {}}, required=["v", "n"]))
    assert check_answer(question, {"v": {"agree": False}, "n": 0}) == {"v": {"agree": False}, "n": 0}


def _hiding(why: dict[str, Any], **predicate: Any) -> dict[str, Any]:
    shown = {**why, "visibleWhen": {"field": "k", **(predicate or {"equals": "o"})}}
    return _object({"k": _TEXT, "why": shown}, required=["why"])


def _groups(group: dict[str, Any]) -> list[dict[str, Any]]:
    other = _object({"kind": {"const": "b"}}, required=["kind"])
    return [
        _object({"home": group}),
        _object({"home": {"$ref": "#/$defs/group"}}, **{"$defs": {"group": group}}),
        _object({"home": {"anyOf": [group, {"type": "null"}]}}),
        _object({"home": {"oneOf": [other, group]}}),
        _object({"home": {"type": "array", "items": group}}),
    ]


@pytest.mark.parametrize("place", range(5))
@pytest.mark.parametrize(("why", "empty"), [(_TEXT, ""), (_LINES, [])])
def test_a_required_field_its_group_hides_stands_as_it_came(place: int, why: dict[str, Any], empty: Any) -> None:
    question = _question(_groups(_hiding(why))[place])

    def answer(k: str) -> dict[str, Any]:
        home = {"k": k, "why": empty}
        return {"k": "o", "home": [home] if place == 4 else home}

    assert check_answer(question, answer("x")) == answer("x")
    with pytest.raises(AnswerMismatchError) as refused:
        check_answer(question, answer("o"))
    assert refused.value.field == "home"


def test_an_optional_group_with_only_a_hidden_field_in_it_demands_nothing() -> None:
    group = _hiding(_TEXT)
    question = _question(_object({"home": {**group, "required": ["k", "why"]}}))
    answer = {"home": {"k": "", "why": "left over"}}
    assert check_answer(question, answer) == answer


@pytest.mark.parametrize("predicate", [{"equals": "o", "in": ["o"]}, {"in": 5}, {"field": 7, "equals": "o"}, {"x": 1}])
def test_a_nested_condition_that_does_not_read_hides_nothing(predicate: dict[str, Any]) -> None:
    question = _question(_object({"home": _hiding(_TEXT, **predicate)}))
    with pytest.raises(AnswerMismatchError):
        check_answer(question, {"home": {"k": "x", "why": ""}})
    assert check_answer(question, {"home": {"k": "x", "why": "y"}}) == {"home": {"k": "x", "why": "y"}}


_NULL = {"type": "null"}


@pytest.mark.parametrize(
    "prop",
    [
        {"type": ["string", "null"]},
        {"anyOf": [_TEXT, _NULL]},
        {"$ref": "#/$defs/maybe"},
        {"anyOf": [_LINES, _NULL]},
        {"anyOf": [_NOTE, _NULL]},
        {"oneOf": [{"type": "integer"}, _object({"kind": {"const": "b"}}), _NULL]},
    ],
)
def test_a_null_a_required_field_takes_is_an_answer(prop: dict[str, Any]) -> None:
    group = _object({"v": prop, "w": {"type": ["string", "null"]}}, required=["v", "w"])
    definitions = {"$defs": {"maybe": {"type": ["string", "null"]}}}
    assert check_answer(_question({**group, **definitions}), {"v": None, "w": None}) == {"v": None, "w": None}
    for required in ([], ["home"]):
        question = _question(_object({"home": group}, required=required, **definitions))
        assert check_answer(question, {"home": {"v": None, "w": None}}) == {"home": {"v": None, "w": None}}


@pytest.mark.parametrize(
    ("prop", "sentence"),
    [(_TEXT, "Enter text"), (_LINES, "Choose from the offered options"), (_NOTE, "Enter a value of the expected kind")],
)
@pytest.mark.parametrize("required", [[], ["v"]])
def test_a_null_a_field_does_not_take_is_refused_as_any_other_value(
    prop: dict[str, Any], sentence: str, required: list[str]
) -> None:
    with pytest.raises(AnswerMismatchError, match=f"^{sentence}$") as refused:
        check_answer(_question(_object({"v": prop}, required=required)), {"v": None})
    assert refused.value.field == "v"


def _mapped(row: dict[str, Any]) -> dict[str, dict[str, Any]]:
    definitions = {"$defs": {"row": row, "map": {"type": "object", "additionalProperties": row}}}
    inside = {
        "map": {"type": "object", "additionalProperties": row},
        "map of references": {"type": "object", "additionalProperties": {"$ref": "#/$defs/row"}},
        "reference to a map": {"$ref": "#/$defs/map"},
        "nullable map": {"anyOf": [{"$ref": "#/$defs/map"}, {"type": "null"}]},
        "named by pattern": {"type": "object", "patternProperties": {"^x": row}},
        "first of a list": {"type": "array", "prefixItems": [row]},
        "list of maps": {"type": "array", "items": {"$ref": "#/$defs/map"}},
    }
    return {name: _object({"v": v}, required=["v"], **definitions) for name, v in inside.items()}


def _held(name: str, value: Any) -> dict[str, Any]:
    if name == "first of a list":
        return {"v": [value]}
    return {"v": [{"x": value}] if name == "list of maps" else {"x": value}}


_MAPS = list(_mapped({}))


@pytest.mark.parametrize("name", _MAPS)
def test_a_blank_choice_picked_in_a_map_or_a_row_by_place_is_an_answer(name: str) -> None:
    picked = _held(name, "")
    assert check_answer(_question(_mapped({"type": "string", "enum": ["", "a"]})[name]), picked) == picked


@pytest.mark.parametrize("name", _MAPS)
def test_a_required_field_hidden_in_a_map_or_a_row_by_place_stands_as_it_came(name: str) -> None:
    hidden = _held(name, {"k": "x", "why": ""})
    assert check_answer(_question(_mapped(_hiding(_TEXT))[name]), hidden) == hidden


def test_a_required_text_left_empty_in_a_row_of_a_map_is_refused() -> None:
    row = _object({"name": _TEXT, "note": _TEXT}, required=["name"])
    rows = {"type": "object", "additionalProperties": row}
    question = _question(_object({"v": rows}, required=["v"]))
    member = _question(_object({"v": {"anyOf": [rows, {"type": "null"}]}}))
    for asked, answer in (
        (question, {"x": {"name": "", "note": ""}}),
        (question, {"x": {"name": "", "note": "a"}}),
        (question, {"x": {"name": "a"}, "y": {"name": "", "note": "a"}}),
        (member, {"x": {"name": "", "note": "a"}}),
        (question, {}),
    ):
        with pytest.raises(AnswerMismatchError) as refused:
            check_answer(asked, {"v": answer})
        assert refused.value.field == "v"
    beside = {"v": {"x": {"name": "a"}, "y": {"name": ""}}}
    assert check_answer(question, beside) == beside
    assert [error.kind for error in form_shape_errors(question, {"v": {}})] == [FormShapeKind.REQUIRED]


@pytest.mark.parametrize(
    ("prop", "value"),
    [
        (True, ""),
        ({"type": "array", "prefixItems": [_TEXT, _TEXT]}, ["", ""]),
        ({"type": "array", "prefixItems": [{"enum": ["", "a"]}], "items": {"type": "integer"}}, [""]),
        ({"type": "object", "patternProperties": {"^x": _TEXT}, "additionalProperties": _TEXT}, {"x": "", "y": ""}),
        ({"type": "object"}, {"a": ""}),
        ({"type": "object", "additionalProperties": True}, {"a": {"b": ""}}),
    ],
)
def test_a_value_the_schema_does_not_describe_stands_as_it_came(prop: Any, value: Any) -> None:
    assert check_answer(_question(_object({"v": prop}, required=["v"])), {"v": value}) == {"v": value}


def test_the_items_a_draft_07_list_describes_by_place_stand_as_they_came() -> None:
    by_place = {"type": "array", "items": [_TEXT, _TEXT]}
    question = _question({"$schema": _DRAFT("draft-07"), **_object({"v": by_place}, required=["v"])})
    assert check_answer(question, {"v": ["", ""]}) == {"v": ["", ""]}
