"""A field left empty that the form's schema demands, wherever the schema says so."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.interactions import AnswerFormat, AnswerMismatchError, FormShapeKind, QuestionFormat
from tai42_kit.interactions.form_fields import FormFields
from tai42_kit.interactions.form_vocabulary import hidden_in_group

from tai42_skeleton.interactions import form_left_empty
from tai42_skeleton.interactions.answer_check import FormFieldRefusedError, check_answer
from tai42_skeleton.interactions.form_left_empty import asked_faults
from tai42_skeleton.interactions.form_schema import form_schema_validator
from tai42_skeleton.interactions.form_shapes import form_shape_errors, prefilled_shape_errors

_TEXT = {"type": "string"}
_LINES = {"type": "array", "items": _TEXT}
_NOTE = {"type": "object", "properties": {"n": _TEXT}}
_DRAFT = "http://json-schema.org/{}/schema#".format


def _object(properties: dict[str, Any], **schema: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties, **schema}


def _question(schema: dict[str, Any]) -> QuestionFormat:
    return QuestionFormat(answer_format=AnswerFormat.FORM, format_payload={"schema": schema})


def _prefilled(schema: dict[str, Any], values: dict[str, Any]) -> QuestionFormat:
    payload = {"schema": schema, "data": {"values": values, "options": {}}}
    return QuestionFormat(answer_format=AnswerFormat.FORM, format_payload=payload)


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
    with pytest.raises(AnswerMismatchError, match=r"^This field is required$" if named else "'v' is a dep") as refused:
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
def test_a_required_field_its_group_hides_leaves_the_answer(place: int, why: dict[str, Any], empty: Any) -> None:
    question = _question(_groups(_hiding(why))[place])

    def answer(k: str) -> dict[str, Any]:
        home = {"k": k, "why": empty}
        return {"k": "o", "home": [home] if place == 4 else home}

    shown = {"k": "x"}
    assert check_answer(question, answer("x")) == {"k": "o", "home": [shown] if place == 4 else shown}
    with pytest.raises(AnswerMismatchError) as refused:
        check_answer(question, answer("o"))
    assert refused.value.field == "home"


@pytest.mark.parametrize("place", range(5))
def test_a_required_field_its_group_hides_is_not_asked_for(place: int) -> None:
    question = _question(_groups(_hiding(_TEXT))[place])

    def answer(k: str) -> dict[str, Any]:
        home = {"k": k}
        return {"k": "o", "home": [{"k": "o", "why": "y"}, home] if place == 4 else home}

    assert check_answer(question, answer("x")) == answer("x")
    with pytest.raises(AnswerMismatchError) as refused:
        check_answer(question, answer("o"))
    assert refused.value.field == "home"


def test_a_group_in_a_group_reads_its_own_condition() -> None:
    question = _question(_object({"home": _object({"k": _TEXT, "in": _hiding(_TEXT)}, required=["in"])}))
    hidden = {"home": {"k": "o", "in": {"k": "x"}}}
    assert check_answer(question, hidden) == hidden
    with pytest.raises(AnswerMismatchError):
        check_answer(question, {"home": {"k": "x", "in": {"k": "o"}}})


@pytest.mark.parametrize("schema", ["https://json-schema.org/draft/2020-12/schema", _DRAFT("draft-07")])
def test_a_group_that_names_its_dialect_hides_its_field(schema: str) -> None:
    question = _question(_object({"home": {"$schema": schema, **_hiding(_TEXT)}}))
    assert check_answer(question, {"home": {"k": "x"}}) == {"home": {"k": "x"}}
    with pytest.raises(AnswerMismatchError):
        check_answer(question, {"home": {"k": "o"}})


def test_a_condition_in_a_group_reads_the_values_as_they_came() -> None:
    shown = _question(_object({"home": _hiding(_TEXT, equals="")}))
    with pytest.raises(AnswerMismatchError):
        check_answer(shown, {"home": {"k": "", "why": "", "n": 1}})
    hidden = _question(_object({"home": _hiding(_TEXT, equals=None)}))
    assert check_answer(hidden, {"home": {"k": "", "n": 1}}) == {"home": {"k": "", "n": 1}}


def test_only_the_hidden_field_of_a_group_is_not_asked_for() -> None:
    group = _hiding(_TEXT)
    question = _question(_object({"home": {**group, "required": ["k", "why", "undeclared"]}}))
    assert check_answer(question, {"home": {"k": "x", "undeclared": 1}}) == {"home": {"k": "x", "undeclared": 1}}
    for home in ({"undeclared": 1}, {"k": "x"}):
        with pytest.raises(AnswerMismatchError):
            check_answer(question, {"home": home})


def test_the_condition_of_a_group_is_read_a_fixed_number_of_times_per_row(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[int] = []

    def counted(nodes: Any, values: Any) -> set[str]:
        reads.append(1)
        return hidden_in_group(nodes, values)

    monkeypatch.setattr(form_left_empty, "hidden_in_group", counted)
    question = _question(_object({"rows": {"type": "array", "items": _hiding(_TEXT)}}))

    def reads_of(count: int) -> int:
        reads.clear()
        assert form_shape_errors(question, {"rows": [{"k": "x"} for _ in range(count)]}) == []
        return len(reads)

    # Of each row: once to read what is left empty, and in each of the two judgments once of the row and once of
    # the form around it; and once of the form to read it.
    assert reads_of(400) == 5 * 400 + 1


def _way(how: str, name: str) -> dict[str, Any]:
    field = {**_TEXT, "visibleWhen": {"field": "how", "equals": how}}
    note = {} if name == "email" else {"note": _TEXT}
    return _object({"how": {"type": "string", "enum": ["mail", "phone"]}, name: field, **note}, required=["how", name])


_WAYS = [_way("mail", "email"), _way("phone", "number")]
_LONG_AND_SHORT = [_hiding(_TEXT), _object({"k": _TEXT}, required=["k"], additionalProperties=False)]
_ASKING_IF = {
    **_object({"k": _TEXT, "why": {**_TEXT, "visibleWhen": {"field": "k", "equals": "o"}}, "more": _TEXT}),
    "if": {"properties": {"why": {**_TEXT, "visibleWhen": {"field": "k", "equals": "o"}}}, "required": ["why"]},
    "then": {"required": ["more"]},
}


def _held_group(group: dict[str, Any], home: dict[str, Any], *, rows: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    # A form that holds ``group`` as its field or as the rows of a list, and ``home`` given in it.
    if rows:
        return _object({"home": {"type": "array", "items": group}}), {"home": [home]}
    return _object({"home": group}), {"home": home}


@pytest.mark.parametrize("rows", [False, True])
@pytest.mark.parametrize(
    ("group", "home"),
    [
        ({"oneOf": _WAYS}, {"how": "mail", "email": "a"}),
        ({"oneOf": _WAYS}, {"how": "phone", "number": "1"}),
        ({"anyOf": _WAYS}, {"how": "mail", "email": "a"}),
        ({"anyOf": _WAYS}, {"how": "phone", "number": "1"}),
        ({"oneOf": _LONG_AND_SHORT}, {"k": "x"}),
        ({"anyOf": _LONG_AND_SHORT}, {"k": "x"}),
        ({"not": _LONG_AND_SHORT[0]}, {"k": "x"}),
        *(
            ({choice: _WAYS[::order]}, {"how": how})
            for choice in ("oneOf", "anyOf")
            for order in (1, -1)
            for how in ("mail", "phone")
        ),
        (_ASKING_IF, {"k": "x"}),
        (_ASKING_IF, {"k": "o", "why": "y", "more": "z"}),
    ],
)
def test_a_rightly_filled_group_is_taken_where_required_tells_its_shapes_apart(
    group: dict[str, Any], home: dict[str, Any], rows: bool
) -> None:
    schema, answer = _held_group(group, home, rows=rows)
    assert check_answer(_question(schema), answer) == answer
    assert prefilled_shape_errors(_prefilled(schema, answer)) == []


@pytest.mark.parametrize("rows", [False, True])
@pytest.mark.parametrize("choice", ["oneOf", "anyOf"])
@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize(
    "home", [{"how": "mail", "email": ""}, {"how": "phone", "number": ""}, {"how": "phone", "note": "x"}]
)
def test_a_shown_field_missing_from_the_shape_an_answer_is_in_is_refused(
    home: dict[str, Any], order: int, choice: str, rows: bool
) -> None:
    schema, answer = _held_group({choice: _WAYS[::order]}, home, rows=rows)
    with pytest.raises(AnswerMismatchError) as refused:
        check_answer(_question(schema), answer)
    assert refused.value.field == "home"


_CALL = _object({"how": _TEXT, "number": _TEXT}, required=["number"])
_FOR_MAIL = {**_TEXT, "visibleWhen": {"field": "how", "equals": "mail"}}
_MAIL = _object({"how": _TEXT, "address": _FOR_MAIL}, required=["address"])
_STANDING: dict[str, Any] = {
    "the form": (lambda way: {"type": "object", **way}, lambda values: values),
    "a group": (lambda way: _object({"home": way}), lambda values: {"home": values}),
    "a row": (lambda way: _object({"home": {"type": "array", "items": way}}), lambda values: {"home": [values]}),
    "an optional group": (
        lambda way: _object({"home": {"anyOf": [way, {"type": "null"}]}}),
        lambda values: {"home": values},
    ),
}


@pytest.mark.parametrize("where", _STANDING)
@pytest.mark.parametrize("choice", ["oneOf", "anyOf"])
@pytest.mark.parametrize("shapes", [[_CALL, _MAIL], [_MAIL, _CALL]], ids=["hidden last", "hidden first"])
def test_a_hidden_field_does_not_count_as_missing_when_the_shape_is_picked(
    shapes: list[dict[str, Any]], choice: str, where: str
) -> None:
    form, answer = _STANDING[where]
    question = _question(form({choice: shapes}))
    for values in ({"how": "other"}, {"how": "mail", "address": "a"}, {"how": "call", "number": "1"}):
        assert check_answer(question, answer(values)) == answer(values)
        assert prefilled_shape_errors(_prefilled(form({choice: shapes}), answer(values))) == []
    for values in ({"how": "mail"}, {"how": "other", "number": ""}):
        with pytest.raises(AnswerMismatchError):
            check_answer(question, answer(values))


@pytest.mark.parametrize("choice", ["oneOf", "anyOf"])
@pytest.mark.parametrize("is_first", [False, True])
def test_a_hidden_field_does_not_count_as_missing_in_a_shape_inside_a_shape(is_first: bool, choice: str) -> None:
    other = _object({"how": _TEXT, "size": _TEXT}, required=["size"])
    inner = {choice: [_CALL, _MAIL]}
    question = _question(_object({"home": {choice: [inner, other] if is_first else [other, inner]}}))
    assert check_answer(question, {"home": {"how": "other"}}) == {"home": {"how": "other"}}
    with pytest.raises(AnswerMismatchError):
        check_answer(question, {"home": {"how": "mail"}})


@pytest.mark.parametrize("choice", ["oneOf", "anyOf"])
@pytest.mark.parametrize("is_first", [False, True])
def test_a_field_missing_under_a_hidden_group_does_not_count_when_the_shape_is_picked(
    is_first: bool, choice: str
) -> None:
    box = _object({"address": _TEXT}, required=["address"], visibleWhen={"field": "how", "equals": "mail"})
    boxed = _object({"how": _TEXT, "box": box})
    plain = _object({"how": _TEXT, "box": {"type": "object"}, "number": _TEXT}, required=["number"])
    question = _question(_object({"home": {choice: [boxed, plain] if is_first else [plain, boxed]}}))
    assert form_shape_errors(question, {"home": {"how": "other", "box": {}}}) == []
    assert form_shape_errors(question, {"home": {"how": "mail", "box": {}}}) != []


def test_each_missing_field_that_is_shown_counts_once_when_the_shape_is_picked(monkeypatch: pytest.MonkeyPatch) -> None:
    counted: list[int] = []
    order_of = FormFields.shape_order

    def counting(self: FormFields, shape: Any, came: Any, *, refused: int, missing: int) -> tuple[int, int, int]:
        counted.append(missing)
        return order_of(self, shape, came, refused=refused, missing=missing)

    monkeypatch.setattr(FormFields, "shape_order", counting)
    fields = {"how": _TEXT, "a": _TEXT, "b": _TEXT, "address": _FOR_MAIL}
    shapes = [_object(fields, required=required) for required in (["a", "b"], ["a", "address"], ["address"])]
    answer = {"home": {"how": "other"}}
    schema = _object({"home": {"anyOf": shapes}})
    missing = list(form_schema_validator(schema)(schema).iter_errors(answer))
    assert asked_faults(missing, answer, schema) == []
    assert counted == [2, 1, 0]


def test_the_shape_its_kind_names_does_not_ask_for_the_field_it_hides() -> None:
    extra = {**_TEXT, "visibleWhen": {"field": "flag", "equals": "yes"}}
    kinds = [
        _object({"kind": {"const": "a"}, "n": _TEXT}, required=["kind", "n"]),
        _object({"kind": {"const": "b"}, "flag": _TEXT, "extra": extra}, required=["kind", "extra"]),
    ]
    question = _question(_object({"home": {"oneOf": kinds}}))
    hidden = {"home": {"kind": "b", "flag": "no"}}
    assert check_answer(question, hidden) == hidden
    for home in ({"kind": "b", "flag": "yes"}, {"kind": "a", "flag": "no"}):
        with pytest.raises(AnswerMismatchError):
            check_answer(question, {"home": home})


@pytest.mark.parametrize("choice", ["oneOf", "anyOf"])
def test_a_choice_in_a_choice_does_not_ask_for_the_field_it_hides(choice: str) -> None:
    def optional(group: dict[str, Any]) -> dict[str, Any]:
        return {choice: [group, {"type": "null"}]}

    group = optional(_object({"in": optional(_hiding(_TEXT))}, required=["in"]))
    question = _question(_object({"home": group}))
    assert check_answer(question, {"home": {"in": {"k": "x"}}}) == {"home": {"in": {"k": "x"}}}
    with pytest.raises(AnswerMismatchError):
        check_answer(question, {"home": {"in": {"k": "o"}}})


def test_a_branch_of_a_condition_does_not_ask_for_the_field_it_hides() -> None:
    v = {**_TEXT, "visibleWhen": {"field": "w", "equals": "o"}}
    branch = {"properties": {"v": v}, "required": ["v"]}
    question = _question(_object({"home": {**_object({"w": _TEXT}), "if": {"required": ["k"]}, "then": branch}}))
    for home in ({"w": "o"}, {"k": "1", "w": "x"}):
        assert check_answer(question, {"home": home}) == {"home": home}
    with pytest.raises(AnswerMismatchError):
        check_answer(question, {"home": {"k": "1", "w": "o"}})


@pytest.mark.parametrize("schema", [{}, {"$schema": _DRAFT("draft-07")}])
def test_a_rule_beside_the_fields_does_not_ask_for_the_one_they_hide(schema: dict[str, Any]) -> None:
    fields = _object(_hiding(_TEXT)["properties"])
    question = _question({**schema, **_object({"home": {"allOf": [fields, {"required": ["why"]}]}})})
    assert check_answer(question, {"home": {"k": "x"}}) == {"home": {"k": "x"}}
    with pytest.raises(AnswerMismatchError):
        check_answer(question, {"home": {"k": "o"}})


def test_a_required_on_the_field_itself_is_not_asked_for_where_the_group_hides_it() -> None:
    why = {**_TEXT, "required": True, "visibleWhen": {"field": "k", "equals": "o"}}
    question = _question({"$schema": _DRAFT("draft-03"), **_object({"home": _object({"k": _TEXT, "why": why})})})
    assert check_answer(question, {"home": {"k": "x"}}) == {"home": {"k": "x"}}
    with pytest.raises(AnswerMismatchError):
        check_answer(question, {"home": {"k": "o"}})


def test_a_field_another_shape_hides_is_asked_for_in_the_shape_that_shows_it() -> None:
    hiding = _object({"kind": {"const": "a"}, **_hiding(_TEXT)["properties"]}, required=["kind", "why"])
    showing = _object({"kind": {"const": "b"}, "why": _TEXT}, required=["kind", "why"])
    question = _question(_object({"home": {"oneOf": [hiding, showing]}}))
    assert check_answer(question, {"home": {"kind": "a"}}) == {"home": {"kind": "a"}}
    with pytest.raises(AnswerMismatchError):
        check_answer(question, {"home": {"kind": "b"}})


def test_a_wrong_value_beside_a_hidden_field_is_refused() -> None:
    group = _hiding(_TEXT)
    group["properties"]["n"] = {"type": "integer"}
    question = _question(_object({"home": {"anyOf": [group, {"type": "null"}]}}))
    for wrong in ("", "a"):
        with pytest.raises(AnswerMismatchError):
            check_answer(question, {"home": {"k": "x", "n": wrong}})


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    "rule", [{"if": {"required": ["k"]}, "then": {"required": ["y"]}}, {"allOf": [{"required": ["y"]}]}]
)
def test_a_field_hidden_with_its_controller_is_not_asked_for(rule: dict[str, Any], nested: bool) -> None:
    def shown_when(field: str) -> dict[str, Any]:
        return {**_TEXT, "visibleWhen": {"field": field, "equals": "o"}}

    form = _object({"k": _TEXT, "x": shown_when("k"), "y": shown_when("x")}, **rule)
    question = _question(_object({"home": form}) if nested else form)

    def answer(**values: str) -> dict[str, Any]:
        return {"home": values} if nested else values

    for empty in ({}, {"y": ""}):
        with pytest.raises(AnswerMismatchError):
            check_answer(question, answer(k="o", x="o", **empty))
        assert check_answer(question, answer(k="x", x="o", **empty)) == answer(k="x")
    assert check_answer(question, answer(k="o", x="n")) == answer(k="o", x="n")


def _shown_when(field: str, value: str, prop: dict[str, Any] = _TEXT) -> dict[str, Any]:
    return {**prop, "visibleWhen": {"field": field, "equals": value}}


_ADDRESS_WITH_NOTE = _object({"kind": _TEXT, "note": _shown_when("kind", "other")}, required=["kind", "note"])
_PERSON = _object({"name": _TEXT, "address": _ADDRESS_WITH_NOTE}, required=["name", "address"])
_COMPANY = _object(
    {"name": _TEXT, "vat": _TEXT, "address": _object({"kind": _TEXT})}, required=["name", "vat", "address"]
)


@pytest.mark.parametrize("choice", ["oneOf", "anyOf"])
@pytest.mark.parametrize("referred", [False, True])
def test_a_shape_is_chosen_by_the_fields_of_its_own_object(choice: str, referred: bool) -> None:
    definitions = {"Person": _PERSON, "Company": _COMPANY}
    shapes = [{"$ref": f"#/$defs/{name}"} for name in definitions] if referred else list(definitions.values())
    question = _question(_object({"home": {choice: shapes}}, **{"$defs": definitions}))
    for home in ({"name": "a", "address": {"kind": "home"}}, {"name": "a", "vat": "x", "address": {"kind": "home"}}):
        assert check_answer(question, {"home": home}) == {"home": home}
    with pytest.raises(AnswerMismatchError) as refused:
        check_answer(question, {"home": {"name": "a", "address": {"kind": "other"}}})
    assert refused.value.field == "home"


def test_the_many_fields_of_an_inner_object_do_not_choose_the_shape() -> None:
    inner = {"p": _TEXT, "q": _TEXT, "r": _TEXT, "s": _shown_when("p", "other")}
    deep = _object({"in": _object(inner, required=["s"])}, required=["in"])
    flat = _object({"a": _TEXT, "in": {"type": "object"}, "b": _TEXT}, required=["b"])
    question = _question(_object({"home": {"oneOf": [deep, flat]}}))
    with pytest.raises(AnswerMismatchError):
        check_answer(question, {"home": {"a": "1", "in": {"p": "1", "q": "2", "r": "3"}}})


_PART = _object({"k": _TEXT, "n": {"type": "integer"}, "z": _shown_when("k", "b")}, required=["z"])
_WITH_PART = _object({"kind": _TEXT, "m": _TEXT, "y": _shown_when("m", "a", _PART)})


@pytest.mark.parametrize("place", range(5))
@pytest.mark.parametrize("part", [{"k": "b"}, {"k": "b", "z": 5}, {"k": "x", "n": "wrong"}, "no object"])
def test_what_is_left_in_a_part_its_group_hides_is_not_judged(place: int, part: Any) -> None:
    question = _question(_groups(_WITH_PART)[place])

    def answer(m: str) -> dict[str, Any]:
        home = {"kind": "a", "m": m, "y": part}
        return {"home": [home] if place == 4 else home}

    shown = {"kind": "a", "m": "b"}
    assert check_answer(question, answer("b")) == {"home": [shown] if place == 4 else shown}
    with pytest.raises(AnswerMismatchError) as refused:
        check_answer(question, answer("a"))
    assert refused.value.field == "home"


_CHAIN_PARTS = [_object({"m": _TEXT, "k": _shown_when("m", "a")}), _object({"d": _shown_when("k", "x")})]


@pytest.mark.parametrize("place", range(6))
@pytest.mark.parametrize(
    "parts",
    [
        [_CHAIN_PARTS[0], {**_CHAIN_PARTS[1], "required": ["d"]}],
        [{**_CHAIN_PARTS[1], "required": ["d"]}, _CHAIN_PARTS[0]],
        [*_CHAIN_PARTS, {"required": ["d"]}],
    ],
)
def test_a_joined_group_asks_for_no_field_whose_controller_another_part_hides(
    place: int, parts: list[dict[str, Any]]
) -> None:
    joined = {"type": "object", "allOf": parts}
    question = _question([*_groups(joined), joined][place])

    def answer(**values: str) -> dict[str, Any]:
        return values if place == 5 else {"home": [values] if place == 4 else values}

    for left in ({}, {"d": ""}):
        assert check_answer(question, answer(m="b", k="x", **left)) == answer(m="b")
        with pytest.raises(AnswerMismatchError):
            check_answer(question, answer(m="a", k="x", **left))
    assert check_answer(question, answer(m="b", k="x", d="y")) == answer(m="b")
    assert check_answer(question, answer(m="a", k="x", d="y")) == answer(m="a", k="x", d="y")


def test_a_refusal_stands_at_the_first_field_the_joined_group_shows_and_lacks() -> None:
    parts = [_CHAIN_PARTS[0], _object({"d": _shown_when("k", "x"), "e": _TEXT}, required=["d", "e"])]
    joined = {"type": "object", "allOf": parts}
    for group in (joined, {"anyOf": [joined, {"type": "null"}]}):
        with pytest.raises(FormFieldRefusedError) as refused:
            check_answer(_question(_object({"home": group})), {"home": {"m": "b", "k": "x"}})
        assert refused.value.place == ("home", "e")


def test_a_joined_group_with_only_hidden_fields_in_it_is_left_empty() -> None:
    whole = _object({name: prop for part in _CHAIN_PARTS for name, prop in part["properties"].items()})
    for group in (whole, {"type": "object", "allOf": _CHAIN_PARTS}):
        question = _question(_object({"home": group}, required=["home"]))
        with pytest.raises(AnswerMismatchError, match=r"^This field is required$"):
            check_answer(question, {"home": {"k": "x", "d": "y"}})


def test_what_a_joined_group_hides_is_not_judged() -> None:
    parts = [_CHAIN_PARTS[0], _object({"d": _shown_when("k", "x", _object({"n": {"type": "integer"}}))})]
    question = _question(_object({"home": {"anyOf": [{"type": "object", "allOf": parts}, {"type": "null"}]}}))
    assert check_answer(question, {"home": {"m": "b", "k": "x", "d": {"n": "w"}}}) == {"home": {"m": "b"}}
    with pytest.raises(AnswerMismatchError):
        check_answer(question, {"home": {"m": "a", "k": "x", "d": {"n": "w"}}})


def test_a_shape_that_refuses_nothing_goes_before_one_with_a_wrong_value_under_a_hidden_field() -> None:
    question = _question(_groups(_WITH_PART)[3])
    with pytest.raises(AnswerMismatchError):
        check_answer(question, {"home": {"m": "b", "y": "no object"}})


def test_a_wrong_value_is_refused_in_the_shape_that_shows_its_field() -> None:
    number = {"type": "integer"}
    hiding = _object({"kind": {"const": "a"}, "n": _shown_when("kind", "z", number)}, required=["kind"])
    showing = _object({"kind": {"const": "b"}, "n": number}, required=["kind"])
    question = _question(_object({"home": {"oneOf": [hiding, showing]}}))
    assert check_answer(question, {"home": {"kind": "a", "n": "x"}}) == {"home": {"kind": "a"}}
    with pytest.raises(AnswerMismatchError):
        check_answer(question, {"home": {"kind": "b", "n": "x"}})


@pytest.mark.parametrize("choice", ["oneOf", "anyOf"])
@pytest.mark.parametrize("order", [1, -1])
def test_a_shape_that_refuses_a_value_under_its_hidden_field_comes_last(choice: str, order: int) -> None:
    size = _shown_when("how", "box", {"type": "integer"})
    mail = _object({"how": _TEXT, "size": size, "box": _TEXT}, required=["how", "box"])
    note = _shown_when("how", "other")
    van = _object({"how": _TEXT, "size": _TEXT, "note": note}, required=["how", "size", "note"])
    question = _question(_object({"home": {choice: [mail, van][::order]}}))
    answer = {"home": {"how": "van", "size": "big"}}
    assert check_answer(question, answer) == answer
    with pytest.raises(AnswerMismatchError):
        check_answer(question, {"home": {"how": "other", "size": "big"}})


def test_a_prefilled_value_of_a_hidden_field_is_judged() -> None:
    form = _object({"m": _TEXT, "n": _shown_when("m", "a", {"type": "integer"})})
    values = {"m": "b", "n": "x"}
    assert [error.field for error in prefilled_shape_errors(_prefilled(form, values))] == ["n"]
    for group in (form, {"anyOf": [form, {"type": "null"}]}):
        nested = _prefilled(_object({"home": group}), {"home": values})
        assert [error.field for error in prefilled_shape_errors(nested)] == ["home"]


def test_a_shown_field_of_the_form_left_empty_is_refused_where_a_rule_demands_it() -> None:
    fields = {"k": _TEXT, "x": _shown_when("k", "o"), "y": _shown_when("x", "o")}
    question = _question(_object(fields, allOf=[{"required": ["y"]}]))
    errors = form_shape_errors(question, {"k": "o", "x": "o", "y": ""})
    assert [(error.field, error.kind) for error in errors] == [("y", FormShapeKind.REQUIRED)]
    assert check_answer(question, {"k": "o", "x": "o", "y": "1"}) == {"k": "o", "x": "o", "y": "1"}
    assert form_shape_errors(question, {"k": "p", "x": "o", "y": ""}) == []


def test_an_answer_two_shapes_take_is_refused() -> None:
    question = _question(_object({"home": {"oneOf": [_hiding(_TEXT), _object({"k": _TEXT})]}}))
    with pytest.raises(AnswerMismatchError):
        check_answer(question, {"home": {"k": "o", "why": "y"}})


@pytest.mark.parametrize("rows", [False, True])
def test_a_prefilled_group_does_not_need_the_required_field_it_hides(rows: bool) -> None:
    for k, kinds in (("x", []), ("o", [FormShapeKind.OTHER])):
        schema, values = _held_group(_hiding(_TEXT), {"k": k}, rows=rows)
        assert [error.kind for error in prefilled_shape_errors(_prefilled(schema, values))] == kinds


def test_an_optional_group_with_only_a_hidden_field_in_it_demands_nothing() -> None:
    group = _hiding(_TEXT)
    question = _question(_object({"home": {**group, "required": ["k", "why"]}}))
    assert check_answer(question, {"home": {"k": "", "why": "left over"}}) == {"home": {"k": ""}}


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
def test_a_required_field_hidden_in_a_map_or_a_row_by_place_leaves_the_answer(name: str) -> None:
    hidden = _held(name, {"k": "x", "why": ""})
    assert check_answer(_question(_mapped(_hiding(_TEXT))[name]), hidden) == _held(name, {"k": "x"})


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
        ({"type": "object"}, {"a": ""}),
        ({"type": "object", "additionalProperties": True}, {"a": {"b": ""}}),
    ],
)
def test_a_value_the_schema_does_not_describe_stands_as_it_came(prop: Any, value: Any) -> None:
    assert check_answer(_question(_object({"v": prop}, required=["v"])), {"v": value}) == {"v": value}


@pytest.mark.parametrize(
    ("prop", "blank"),
    [
        ({"type": "array", "prefixItems": [_TEXT, _TEXT]}, ["", ""]),
        ({"type": "object", "patternProperties": {"^x": _TEXT}, "additionalProperties": _TEXT}, {"x": "", "y": ""}),
    ],
)
def test_a_list_by_place_and_fields_by_a_pattern_left_empty_are_not_given(prop: Any, blank: Any) -> None:
    with pytest.raises(AnswerMismatchError, match=r"^This field is required$"):
        check_answer(_question(_object({"v": prop}, required=["v"])), {"v": blank})
    offered = {"type": "array", "prefixItems": [{"enum": ["", "a"]}], "items": {"type": "integer"}}
    assert check_answer(_question(_object({"v": offered}, required=["v"])), {"v": [""]}) == {"v": [""]}


def test_the_items_a_draft_07_list_describes_by_place_left_empty_are_not_given() -> None:
    by_place = {"type": "array", "items": [_TEXT, _TEXT]}
    question = _question({"$schema": _DRAFT("draft-07"), **_object({"v": by_place}, required=["v"])})
    assert check_answer(question, {"v": ["", "a"]}) == {"v": ["", "a"]}
    with pytest.raises(AnswerMismatchError, match=r"^This field is required$"):
        check_answer(question, {"v": ["", ""]})
