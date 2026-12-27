"""Which schema changes narrow what a record may hold, and the place each refusal names."""

from __future__ import annotations

import copy
import itertools
import json
from typing import Any

import pytest
from tai42_contract.states.errors import SchemaValidationError

from tai42_kit.states.schema_narrowing import narrowing_reasons
from tai42_kit.states.schema_rules import validate_schema
from tai42_kit.states.templates import StateTemplate, compose_effective_schema, validate_template
from tai42_kit.states.templates.trace import inject_trace


def _state(properties: dict[str, Any], **root: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties, **root}


def _reasons(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    validate_schema(old)
    validate_schema(new)
    return narrowing_reasons(old, new)


def _tagged(tag: str, required: tuple[str, ...] = ("kind",), **fields: Any) -> dict[str, Any]:
    return {"type": "object", "properties": {"kind": {"const": tag}, **fields}, "required": list(required)}


def _untyped(tag: str, **fields: Any) -> dict[str, Any]:
    return {"properties": {"kind": {"const": tag}, **fields}, "required": ["kind"]}


_TREE = {"type": "object", "properties": {"next": {"$ref": "#/$defs/node"}}}

_COMPATIBLE = {
    "the same schema": ({"type": "string"}, {"type": "string"}),
    "a reworded description and title": (
        {"type": "string", "title": "A", "description": "a"},
        {"type": "string", "title": "B", "description": "b"},
    ),
    "an added description": ({"type": "string"}, {"type": "string", "description": "b", "examples": ["x"]}),
    "a changed keyword no validator acts on": ({"x-hint": "a"}, {"x-hint": "b", "x-order": 1}),
    "a field named like an annotation, reworded": (
        {"type": "object", "properties": {"title": {"type": "string", "title": "A"}}},
        {"type": "object", "properties": {"title": {"type": "string", "title": "B"}}},
    ),
    "an added choice value": ({"enum": ["a", "b"]}, {"enum": ["b", "c", "a"]}),
    "a single value that becomes a list holding it": ({"const": "a"}, {"enum": ["a", "b"]}),
    "a dropped value list": ({"type": "string", "enum": ["a"]}, {"type": "string"}),
    "an added titled choice": (
        {"oneOf": [{"const": "a", "title": "A"}]},
        {"oneOf": [{"const": "b", "title": "B"}, {"const": "a", "title": "Aa"}]},
    ),
    "an added titled choice that names its type": (
        {"oneOf": [{"type": "string", "const": "a"}]},
        {"oneOf": [{"type": "string", "const": "a"}, {"type": "string", "const": "b"}]},
    ),
    "an added titled choice of a nullable field": (
        {"oneOf": [{"const": "a"}, {"type": "null"}]},
        {"oneOf": [{"const": "a"}, {"const": "b"}, {"type": "null"}]},
    ),
    "a value list opened to its type": ({"enum": ["a", "b"]}, {"type": "string"}),
    "a value list that now names its type": ({"enum": ["a"]}, {"type": "string", "enum": ["a"]}),
    "a changed format, which no record is checked against": (
        {"type": "string", "format": "date"},
        {"type": "string", "format": "email"},
    ),
    "limits that refuse nothing": ({}, {"minLength": 0, "minItems": 0, "minProperties": 0, "uniqueItems": False}),
    "items that no longer need to differ": ({"uniqueItems": True}, {"uniqueItems": False}),
    "fewer items that must match": (
        {"contains": {"type": "string"}, "minContains": 2},
        {"contains": {"type": "string"}, "minContains": 1},
    ),
    "a branch added between two others": (
        {"anyOf": [{"type": "string"}, {"type": "null"}]},
        {"anyOf": [{"type": "string"}, {"type": "integer"}, {"type": "null"}]},
    ),
    "a field that becomes nullable": ({"type": "string"}, {"anyOf": [{"type": "string"}, {"type": "null"}]}),
    "a union respelled as a list of types": (
        {"anyOf": [{"type": "string"}, {"type": "null"}]},
        {"type": ["string", "null"]},
    ),
    "a list of types respelled as a union": (
        {"type": ["string", "null"]},
        {"anyOf": [{"type": "string"}, {"type": "null"}]},
    ),
    "a union opened to anything": ({"anyOf": [{"type": "string"}, {"type": "null"}]}, {}),
    "a value list respelled as titled choices": ({"enum": ["a", "b"]}, {"oneOf": [{"const": "a"}, {"const": "b"}]}),
    "an added optional field of a tagged variant": (
        {"oneOf": [_tagged("a"), _tagged("b")]},
        {"oneOf": [_tagged("a", n={"type": "string"}), _tagged("b")]},
    ),
    "an added tagged variant": (
        {"oneOf": [_tagged("a"), _tagged("b")]},
        {"oneOf": [_tagged("a"), _tagged("b"), _tagged("c")]},
    ),
    "an added optional field of a variant whose tag has a default": (
        {"oneOf": [_tagged("a", required=()), _tagged("b", required=())]},
        {"oneOf": [_tagged("a", required=(), n={"type": "string"}), _tagged("b", required=())]},
    ),
    "an added optional field of a variant nested in a tagged union": (
        {"oneOf": [{"oneOf": [_tagged("a"), _tagged("b")]}, _tagged("c")]},
        {"oneOf": [{"oneOf": [_tagged("a", n={"type": "string"}), _tagged("b")]}, _tagged("c")]},
    ),
    "a variant added to a union whose type is stated beside it": (
        {"type": "object", "oneOf": [_untyped("a"), _untyped("b")]},
        {"type": "object", "oneOf": [_untyped("a", n={"type": "string"}), _untyped("b"), _untyped("c")]},
    ),
    "a type moved into the branches beside it": (
        {"type": "object", "anyOf": [{"required": ["a"]}, {"required": ["b"]}]},
        {"anyOf": [{"type": "object", "required": ["a"]}, {"type": "object", "required": ["b"]}]},
    ),
    "an integer branch beside a number type": (
        {"type": "number", "oneOf": [{"type": "integer"}, {"type": "number", "minimum": 1}]},
        {"type": "number", "oneOf": [{"type": "integer"}, {"type": "number", "minimum": 1}], "title": "x"},
    ),
    "a yes-or-no field given named choices": (
        {"type": "boolean"},
        {"oneOf": [{"const": True, "title": "Yes"}, {"const": False, "title": "No"}]},
    ),
    "an optional yes-or-no field given a value list": (
        {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
        {"enum": [True, False, None]},
    ),
    "an integer's strict lower limit written as the next integer": (
        {"type": "integer", "exclusiveMinimum": 0},
        {"type": "integer", "minimum": 1},
    ),
    "an integer's upper limit written as the next strict one": (
        {"type": "integer", "maximum": 4},
        {"type": "integer", "exclusiveMaximum": 5},
    ),
    "a strict lower limit made inclusive": ({"exclusiveMinimum": 0}, {"minimum": 0}),
    "an inclusive lower limit lowered to a strict one": ({"minimum": 1}, {"exclusiveMinimum": 0}),
    "a strict upper limit made inclusive": ({"exclusiveMaximum": 1}, {"maximum": 1}),
    "a limit added beside a tighter one": ({"minimum": 1}, {"minimum": 1, "exclusiveMinimum": 0}),
    "a single allOf entry written in place": ({"allOf": [_tagged("a")], "description": "x"}, _tagged("a")),
    "a value list opened to a limited type it fits": (
        {"enum": ["a", "b"]},
        {"type": "string", "minLength": 1, "maxLength": 50, "pattern": "^[a-z]$"},
    ),
    "equal numbers spelled differently": ({"enum": [1]}, {"enum": [1.0, 2]}),
    "an added type with its own limits": (
        {"type": "string"},
        {
            "type": ["string", "integer", "array", "object"],
            "minimum": 0,
            "items": {"type": "string"},
            "properties": {"a": {}},
            "required": ["a"],
            "additionalProperties": False,
        },
    ),
    "a reference into a meta-schema": (
        {"$ref": "https://json-schema.org/draft/2020-12/meta/validation"},
        {"$ref": "https://json-schema.org/draft/2020-12/meta/validation", "title": "A"},
    ),
    "a negated reference into a meta-schema": (
        {"not": {"$ref": "https://json-schema.org/draft/2020-12/meta/validation#/$defs/stringArray"}},
        {"not": {"$ref": "https://json-schema.org/draft/2020-12/meta/validation#/$defs/stringArray"}},
    ),
    "an added optional nested field": (
        {"type": "object", "properties": {"a": {"type": "string"}}},
        {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}}},
    ),
    "an added optional field of a list item": (
        {"type": "array", "items": {"type": "object", "properties": {}}},
        {"type": "array", "items": {"type": "object", "properties": {"b": {"type": "string"}}}},
    ),
    "a field that is no longer required": (
        {"type": "object", "properties": {"a": {}}, "required": ["a"]},
        {"type": "object", "properties": {"a": {}}},
    ),
    "an added accepted type": ({"type": "string"}, {"type": ["string", "null"]}),
    "an integer that becomes a number": ({"type": "integer"}, {"type": "number"}),
    "a raised upper and a lowered lower limit": (
        {"type": "string", "maxLength": 5, "minLength": 2},
        {"type": "string", "maxLength": 9, "minLength": 1},
    ),
    "dropped limits": ({"type": "string", "maxLength": 5, "pattern": "^a"}, {"type": "string"}),
    "an object opened to other keys": (
        {"type": "object", "additionalProperties": False},
        {"type": "object", "additionalProperties": {"type": "string"}},
    ),
    "an added branch": (
        {"anyOf": [{"type": "string"}, {"type": "null"}]},
        {"anyOf": [{"type": "string"}, {"type": "null"}, {"type": "integer"}]},
    ),
    "a loosened branch of a conjunction": (
        {"allOf": [{"enum": ["a"]}]},
        {"allOf": [{"enum": ["a", "b"]}]},
    ),
    "a reworded branch of a keyword compared whole": (
        {"oneOf": [{"type": "string", "title": "A"}, {"type": "null"}]},
        {"oneOf": [{"type": "string", "title": "B"}, {"type": "null"}]},
    ),
}

_NARROWING = {
    "a removed nested field": (
        {"type": "object", "properties": {"a": {"type": "string"}}},
        {"type": "object", "properties": {}},
        ["$.f.a: the field is removed"],
    ),
    "a renamed field": (
        {"type": "object", "properties": {"a": {"type": "string"}}},
        {"type": "object", "properties": {"b": {"type": "string"}}},
        ["$.f.a: the field is removed"],
    ),
    "a field removed with the item schema that declared it": (
        {"type": "array", "items": {"type": "object", "properties": {"a": {}}}},
        {"type": "array"},
        ["$.f[].a: the field is removed"],
    ),
    "a changed type": ({"type": "integer"}, {"type": "string"}, ["$.f: type(s) ['integer'] no longer accepted"]),
    "a number that becomes an integer": (
        {"type": "number"},
        {"type": "integer"},
        ["$.f: type(s) ['number'] no longer accepted"],
    ),
    "a type limited for the first time": ({}, {"type": "string"}, ["$.f: the type is now limited to ['string']"]),
    "a removed choice value": ({"enum": ["a", "b"]}, {"enum": ["b"]}, ['$.f: accepted value(s) ["a"] removed']),
    "a value list added": (
        {"type": "string"},
        {"type": "string", "enum": ["a"]},
        ["$.f: the accepted values are now a fixed list"],
    ),
    "a removed titled choice": (
        {"oneOf": [{"const": "a", "title": "A"}, {"const": "b"}]},
        {"oneOf": [{"const": "b"}]},
        ['$.f: accepted value(s) ["a"] removed'],
    ),
    "a boolean choice replaced by a number": (
        {"enum": [True]},
        {"enum": [1]},
        ["$.f: accepted value(s) [true] removed"],
    ),
    "a new required field": (
        {"type": "object", "properties": {"a": {}}},
        {"type": "object", "properties": {"a": {}, "b": {}}, "required": ["b"]},
        ["$.f.b: the field is now required"],
    ),
    "a lowered upper limit": ({"maxLength": 5}, {"maxLength": 4}, ["$.f: maxLength is tightened from 5 to 4"]),
    "a raised lower limit": ({"minimum": 1}, {"minimum": 2}, ["$.f: minimum is tightened from 1 to 2"]),
    "an added limit": ({}, {"maxItems": 3}, ["$.f: maxItems 3 is added"]),
    "an added pattern": ({}, {"pattern": "^a"}, ["$.f: pattern is added"]),
    "a changed pattern": ({"pattern": "^a"}, {"pattern": "^b"}, ["$.f: pattern is changed"]),
    "an object closed to other keys": (
        {"type": "object"},
        {"type": "object", "additionalProperties": False},
        ["$.f.*: no value is accepted any more"],
    ),
    "a narrowed map value": (
        {"type": "object", "additionalProperties": {"type": ["string", "null"]}},
        {"type": "object", "additionalProperties": {"type": "string"}},
        ["$.f.*: type(s) ['null'] no longer accepted"],
    ),
    "a removed branch": (
        {"anyOf": [{"type": "string"}, {"type": "null"}]},
        {"anyOf": [{"type": "string"}]},
        ["$.f: accepted value(s) [null] removed"],
    ),
    "a removed branch of a type": (
        {"anyOf": [{"type": "string"}, {"type": "integer"}]},
        {"anyOf": [{"type": "string"}, {"type": "null"}]},
        ["$.f: no branch is compatible with the accepted type(s) ['integer']"],
    ),
    "a field removed from one model of a plain union": (
        {
            "anyOf": [
                {"type": "object", "properties": {"x": {}, "z": {}}, "required": ["x"]},
                {"type": "object", "properties": {"y": {}}, "required": ["y"]},
            ]
        },
        {
            "anyOf": [
                {"type": "object", "properties": {"x": {}}, "required": ["x"]},
                {"type": "object", "properties": {"y": {}}, "required": ["y"]},
            ]
        },
        [
            "$.f: no branch is compatible with the accepted type(s) ['object'] "
            "($.f.z: the field is removed; $.f.y: the field is now required)"
        ],
    ),
    "an inclusive lower limit made strict": (
        {"minimum": 0},
        {"exclusiveMinimum": 0},
        ["$.f: minimum 0 is tightened to exclusiveMinimum 0"],
    ),
    "a number's strict lower limit raised to the next integer": (
        {"type": "number", "exclusiveMinimum": 0},
        {"type": "number", "minimum": 1},
        ["$.f: exclusiveMinimum 0 is tightened to minimum 1"],
    ),
    "a yes-or-no field limited to one value": (
        {"type": "boolean"},
        {"const": True},
        ["$.f: accepted value(s) [false] removed"],
    ),
    "an added strict limit": ({}, {"exclusiveMaximum": 3}, ["$.f: exclusiveMaximum 3 is added"]),
    "a tagged variant with two changed fields": (
        {"anyOf": [_tagged("a", x={"type": "string"}, y={"type": "string"}), _tagged("b", x={"type": "string"})]},
        {"anyOf": [_tagged("a", x={"type": "integer"}, y={"type": "integer"}), _tagged("b", x={"type": "string"})]},
        ["$.f.x: type(s) ['string'] no longer accepted", "$.f.y: type(s) ['string'] no longer accepted"],
    ),
    "variants that are no longer told apart": (
        {"oneOf": [_tagged("a"), _tagged("b")]},
        {"oneOf": [_tagged("a"), {"type": "object"}]},
        ["$.f: oneOf is changed"],
    ),
    "a removed value of a listing branch": (
        {"oneOf": [{"enum": ["a", "c"]}]},
        {"oneOf": [{"enum": ["b", "c"]}]},
        ['$.f: accepted value(s) ["a"] removed'],
    ),
    "a field removed from a branch that moved": (
        {"anyOf": [{"type": "object", "properties": {"a": {}, "b": {}}}, {"type": "null"}]},
        {"anyOf": [{"type": "null"}, {"type": "object", "properties": {"a": {}}}]},
        ["$.f.b: the field is removed"],
    ),
    "a titled choice listed twice, which is then never accepted": (
        {"oneOf": [{"const": "a"}]},
        {"oneOf": [{"const": "a"}, {"const": "a"}]},
        ['$.f: accepted value(s) ["a"] removed'],
    ),
    "a value list that leaves out the single value": (
        {"const": "a"},
        {"const": "a", "enum": ["b"]},
        ['$.f: accepted value(s) ["a"] removed'],
    ),
    "one more item that must match": (
        {"contains": {"type": "string"}, "minContains": 0},
        {"contains": {"type": "string"}},
        ["$.f: minContains is tightened from 0 to 1"],
    ),
    "another meta-schema referenced": (
        {"$ref": "https://json-schema.org/draft/2020-12/meta/validation"},
        {"$ref": "https://json-schema.org/draft/2020-12/meta/core"},
        ["$.f: $ref is changed"],
    ),
    "keys no longer allowed beside a closed object": (
        {"additionalProperties": True, "unevaluatedProperties": False},
        {"unevaluatedProperties": False},
        ["$.f: additionalProperties is removed"],
    ),
    "a loosened negation": (
        {"not": {"enum": ["a"]}},
        {"not": {"enum": ["a", "b"]}},
        ["$.f: not is changed"],
    ),
    "a loosened condition": (
        {"if": {"minimum": 5}, "then": {"maximum": 9}},
        {"if": {"minimum": 4}, "then": {"maximum": 9}},
        ["$.f: if is changed"],
    ),
    "a tightened consequence of a condition": (
        {"if": {"minimum": 5}, "then": {"maximum": 9}},
        {"if": {"minimum": 5}, "then": {"maximum": 8}},
        ["$.f: then is changed"],
    ),
}


@pytest.mark.parametrize(("old", "new"), _COMPATIBLE.values(), ids=_COMPATIBLE.keys())
def test_a_compatible_change_has_no_reason(old: dict[str, Any], new: dict[str, Any]) -> None:
    assert _reasons(_state({"f": old}), _state({"f": new})) == []


@pytest.mark.parametrize(("old", "new", "reasons"), _NARROWING.values(), ids=_NARROWING.keys())
def test_a_narrowing_change_names_its_place(old: dict[str, Any], new: dict[str, Any], reasons: list[str]) -> None:
    assert _reasons(_state({"f": old}), _state({"f": new})) == reasons


def test_a_referenced_schema_is_compared_where_it_is_used() -> None:
    def level(values: list[str]) -> dict[str, Any]:
        return _state({"f": {"$ref": "#/$defs/level"}}, **{"$defs": {"level": {"enum": values}}})

    assert _reasons(level(["a"]), level(["a", "b"])) == []
    assert _reasons(level(["a", "b"]), level(["a"])) == ['$.f: accepted value(s) ["b"] removed']


def test_every_field_that_uses_a_narrowed_definition_is_named() -> None:
    def level(values: list[str]) -> dict[str, Any]:
        fields = {name: {"$ref": "#/$defs/level"} for name in ("a", "b")}
        return _state(fields, **{"$defs": {"level": {"enum": values}}})

    assert _reasons(level(["x", "y"]), level(["x"])) == [
        '$.a: accepted value(s) ["y"] removed',
        '$.b: accepted value(s) ["y"] removed',
    ]


def test_an_inline_schema_moved_to_a_definition_is_compatible() -> None:
    node = {"type": "object", "properties": {"x": {"type": "string"}}}
    old = _state({"f": node})
    assert _reasons(old, _state({"f": {"$ref": "#/$defs/n"}}, **{"$defs": {"n": node}})) == []
    optional = {"anyOf": [{"$ref": "#/$defs/n"}, {"type": "null"}]}
    assert _reasons(old, _state({"f": optional}, **{"$defs": {"n": node}})) == []


def test_a_closed_object_reached_only_by_pointer_is_compared() -> None:
    def shape(**keywords: Any) -> dict[str, Any]:
        closed = {"type": "object", "unevaluatedProperties": False, **keywords}
        return _state({"f": {"$ref": "#/shapes/a"}}, shapes={"a": closed})

    assert _reasons(shape(additionalProperties=True), shape()) == ["$.f: additionalProperties is removed"]


@pytest.mark.parametrize("leaf", [{"const": 1}, {"type": "string"}])
def test_choices_that_repeat_a_definition_at_every_level_are_read_once(leaf: dict[str, Any]) -> None:
    levels = {f"l{i}": {"anyOf": [{"$ref": f"#/$defs/l{i + 1}"}] * 2} for i in range(40)}
    old = _state({"f": {"$ref": "#/$defs/l0"}}, **{"$defs": {**levels, "l40": leaf}})
    assert _reasons(old, copy.deepcopy(old)) == []


@pytest.mark.parametrize("keyword", ["anyOf", "oneOf"])
def test_a_union_of_models_that_hold_each_other_is_compared_in_time(keyword: str) -> None:
    size = 16

    def models(**added: Any) -> dict[str, Any]:
        union = {keyword: [{"$ref": f"#/$defs/m{i}"} for i in range(size)]}
        tag: dict[str, Any] = {"kind": {}} if keyword == "anyOf" else {}
        definitions = {
            f"m{i}": {
                "type": "object",
                "properties": {"left": union, "right": union, f"f{i}": {}, **(tag or {"kind": {"const": i}})},
                "required": ["left", "right", f"f{i}", "kind"],
            }
            for i in range(size)
        }
        definitions[f"m{size - 1}"]["properties"].update(added)
        return _state({"f": {"$ref": "#/$defs/m0"}}, **{"$defs": json.loads(json.dumps(definitions))})

    assert _reasons(models(), models(added={"type": "string"})) == []


def test_a_definition_first_met_in_a_union_is_told_in_full_where_it_is_used_alone() -> None:
    def schema(kind: str) -> dict[str, Any]:
        first = {"type": "object", "properties": {"x": {"type": kind}, "y": {"type": kind}}}
        second = {"type": "object", "properties": {"q": {}}, "required": ["q"]}
        return _state(
            {"a": {"anyOf": [{"$ref": "#/$defs/A"}, {"$ref": "#/$defs/B"}]}, "b": {"$ref": "#/$defs/A"}},
            **{"$defs": {"A": first, "B": second}},
        )

    assert _reasons(schema("string"), schema("integer"))[-2:] == [
        "$.b.x: type(s) ['string'] no longer accepted",
        "$.b.y: type(s) ['string'] no longer accepted",
    ]


def test_a_reason_two_branches_share_is_given_once() -> None:
    old = _state({"f": {"anyOf": [{"type": "string", "minLength": 1}, {"type": "string", "minLength": 2}]}})
    new = _state({"f": {"type": "integer"}})
    assert _reasons(old, new) == ["$.f: type(s) ['string'] no longer accepted"]


def test_schemas_whose_references_nest_too_deeply_to_compare_are_refused() -> None:
    def chain(leaf: str) -> dict[str, Any]:
        levels = {f"l{i}": {"properties": {"a": {"$ref": f"#/$defs/l{i + 1}"}}} for i in range(1000)}
        return _state({"f": {"$ref": "#/$defs/l0"}}, **{"$defs": {**levels, "l1000": {"type": leaf}}})

    with pytest.raises(SchemaValidationError, match="nests too deeply to compare"):
        narrowing_reasons(chain("integer"), chain("number"))


def test_what_a_failed_branch_assumed_is_compared_again() -> None:
    def pair(name: str, label: dict[str, Any]) -> dict[str, Any]:
        return {
            name: {"type": "object", "properties": {"child": {"$ref": f"#/$defs/{name}-child"}, "label": label}},
            f"{name}-child": {"type": "object", "properties": {"up": {"$ref": f"#/$defs/{name}"}}},
        }

    old = _state(
        {"f": {"anyOf": [{"$ref": "#/$defs/node"}]}, "g": {"$ref": "#/$defs/node-child"}},
        **{"$defs": pair("node", {"type": "string"})},
    )
    new = _state(
        {"f": {"anyOf": [{"$ref": "#/$defs/node"}, {"$ref": "#/$defs/open"}]}, "g": {"$ref": "#/$defs/node-child"}},
        **{"$defs": {**pair("node", {"type": "integer"}), **pair("open", {})}},
    )
    assert _reasons(old, new) == ["$.g.up.label: type(s) ['string'] no longer accepted"]


def test_a_definition_used_many_times_over_is_compared_once() -> None:
    def doubling(leaf: str) -> dict[str, Any]:
        levels = {
            f"l{i}": {"type": "object", "properties": {n: {"$ref": f"#/$defs/l{i + 1}"} for n in "ab"}}
            for i in range(40)
        }
        return _state({"f": {"$ref": "#/$defs/l0"}}, **{"$defs": {**levels, "l40": {"type": leaf}}})

    assert _reasons(doubling("integer"), doubling("number")) == []
    assert len(_reasons(doubling("number"), doubling("integer"))) == 41


def test_a_renamed_definition_and_a_dropped_unused_one_are_compatible() -> None:
    old = _state({"f": {"$ref": "#/$defs/a"}}, **{"$defs": {"a": {"type": "string"}, "unused": {"type": "null"}}})
    new = _state({"f": {"$ref": "#/$defs/b"}}, **{"$defs": {"b": {"type": "string"}}})
    assert _reasons(old, new) == []


def test_a_definition_loosened_under_a_negation_narrows() -> None:
    def negated(values: list[str]) -> dict[str, Any]:
        return _state({"f": {"not": {"$ref": "#/$defs/a"}}}, **{"$defs": {"a": {"enum": values}}})

    assert _reasons(negated(["a"]), negated(["a", "b"])) == ["$.f: not is changed"]
    assert _reasons(negated(["a"]), negated(["a"])) == []


def test_a_recursive_schema_is_compared_to_its_end() -> None:
    wider = {"type": "object", "properties": {**_TREE["properties"], "label": {"type": "string"}}}
    old = _state({"f": {"$ref": "#/$defs/node"}}, **{"$defs": {"node": _TREE}})
    new = _state({"f": {"$ref": "#/$defs/node"}}, **{"$defs": {"node": wider}})
    assert _reasons(old, new) == []
    assert _reasons(new, old) == ["$.f.label: the field is removed"]


def test_every_reason_of_a_change_is_named() -> None:
    old = _state({"a": {"type": "string"}, "b": {"type": "string"}})
    new = _state({"b": {"type": "integer"}, "c": {}}, required=["c"])
    assert _reasons(old, new) == [
        "$.a: the field is removed",
        "$.b: type(s) ['string'] no longer accepted",
        "$.c: the field is now required",
    ]


def _contact(*, note: bool = False) -> dict[str, Any]:
    """A union of two models nothing tells apart."""
    added = {"note": {"type": "string"}} if note else {}
    fields = {"email": {"type": "string"}, "phone": {"type": "string"}, **added}
    return {"oneOf": [{"type": "object", "properties": fields, "required": [name]} for name in ("email", "phone")]}


@pytest.mark.parametrize("keyword", ["anyOf", "oneOf"])
def test_an_unchanged_union_of_look_alike_models_leaves_an_added_field_compatible(keyword: str) -> None:
    contact = {keyword: [{"type": "null"}, _contact()]}
    old = _state({"contact": contact})
    assert _reasons(old, _state({"contact": copy.deepcopy(contact), "note": {"type": "string"}})) == []


def test_a_union_of_look_alike_models_made_nullable_or_opened_is_compatible() -> None:
    old = _state({"contact": _contact()})
    assert _reasons(old, _state({"contact": {"anyOf": [_contact(), {"type": "null"}]}})) == []
    assert _reasons(old, _state({"contact": {"anyOf": _contact()["oneOf"]}})) == []


def test_a_changed_union_of_look_alike_models_is_told_as_one_change() -> None:
    old = _state({"contact": {"anyOf": [{"type": "null"}, _contact()]}})
    new = _state({"contact": {"anyOf": [{"type": "null"}, _contact(note=True)]}})
    assert _reasons(old, new) == ["$.contact: oneOf is changed"]


@pytest.mark.parametrize("swapped", [False, True])
def test_two_variants_with_no_value_in_common_are_told_apart_in_either_order(swapped: bool) -> None:
    def union(**added: Any) -> dict[str, Any]:
        variants = [
            {"type": "object", "properties": {"v": {"type": "integer"}, **added}},
            {"type": "object", "properties": {"v": {"const": "x"}}},
        ]
        return _state({"f": {"oneOf": variants[::-1] if swapped else variants}})

    assert _reasons(union(), union(n={"type": "string"})) == []


def test_a_dependent_schema_is_compared_by_what_it_asks() -> None:
    def field(least: int) -> dict[str, Any]:
        return _state({"f": {"type": "object", "dependentSchemas": {"a": {"minProperties": least}}}})

    assert _reasons(field(3), field(2)) == []
    assert _reasons(field(2), field(3)) == ["$.f: minProperties is tightened from 2 to 3"]
    assert _reasons(_state({"f": {"type": "object"}}), field(2)) == ["$.f: minProperties is tightened from 0 to 2"]


@pytest.mark.parametrize(
    "rule",
    [
        {"minProperties": 1},
        {"maxProperties": 3},
        {"patternProperties": {"^[a-z_]+$": {"type": "integer"}}},
        {"propertyNames": {"pattern": "^[a-z]+$"}},
        {"additionalProperties": False, "properties": {"a": {"type": "string"}}},
    ],
)
def test_a_schema_that_starts_to_admit_the_write_stamp_is_compatible(rule: dict[str, Any]) -> None:
    schema = _state({"f": {"type": ["object", "null"], **rule}})
    assert _reasons(schema, inject_trace(schema)) == []


def _traced(name: str, schema: dict[str, Any], *, on: bool = True, **more: Any) -> StateTemplate:
    return validate_template(
        {"kind": "state-template", "name": name, "schema": schema, "trace": {"enabled": on}, **more}
    )


_HELD = {"type": "object", "properties": {"q": {"type": "integer"}}, "maxProperties": 2}
_HOLDING_AN_OBJECT = {
    "a key pattern": {"type": "object", "patternProperties": {"^k": _HELD, "^[a-z_]+$": _HELD}},
    "not": {"not": {"type": "object", "required": ["b"]}},
    "if and then": {"if": {"type": "object", "required": ["b"]}, "then": {"type": "object", "required": ["c"]}},
    "a list's first items": {"type": "array", "prefixItems": [_HELD]},
    "a list's asked-for item": {"type": "array", "contains": _HELD},
    "variants not told apart": {
        "oneOf": [{"type": "object", "required": ["a"]}, {"type": "object", "required": ["b"]}],
    },
    "variants beside their type": {"type": "object", "anyOf": [{"required": ["a"]}, {"minProperties": 2}]},
}


@pytest.mark.parametrize("held", _HOLDING_AN_OBJECT.values(), ids=_HOLDING_AN_OBJECT.keys())
@pytest.mark.parametrize("path", [[], ["box"]], ids=["the whole state", "one attachment"])
def test_room_for_the_write_stamp_in_an_object_under_any_keyword_is_compatible(
    held: dict[str, Any], path: list[str]
) -> None:
    held = copy.deepcopy(held)
    if not path:
        old = _state({"f": held})
        new = inject_trace(old)
    else:
        base = _state({"own": _HELD})
        old, new = (
            compose_effective_schema(base, [(_traced("notes", _state({"f": held}), on=on), path, {})])
            for on in (False, True)
        )
        assert new["properties"]["own"] == _HELD
    assert new != old
    assert _reasons(old, new) == []


def test_a_reference_into_a_key_pattern_the_stamp_renames_is_compatible() -> None:
    entry = {"type": "object", "not": {"$ref": "#/properties/f/patternProperties/%5E%5Ba-z_%5D+$/properties/q"}}
    old = _state(
        {"f": {"type": "object", "patternProperties": {"^[a-z_]+$": _HELD}}, "g": {"not": entry}},
    )
    assert _reasons(old, inject_trace(old)) == []


_TITLED = {"type": "object", "properties": {"title": {"type": "string"}}}
_TO_THE_TITLED = {"$ref": "#/properties/y"}


@pytest.mark.parametrize(
    "holder",
    [
        {"type": "array", "items": _TO_THE_TITLED},
        _TO_THE_TITLED,
        {"anyOf": [_TO_THE_TITLED, {"type": "null"}]},
        {"type": "object", "additionalProperties": _TO_THE_TITLED},
        {"type": "object", "properties": {"k": _TO_THE_TITLED}},
    ],
    ids=["a list", "a lone reference", "a nullable reference", "an object's other keys", "an object's field"],
)
def test_room_for_the_write_stamp_inside_an_object_another_field_refers_to_is_compatible(
    holder: dict[str, Any],
) -> None:
    base = copy.deepcopy(_state({"y": _TITLED, "history": holder}))
    text = {"type": "object", "properties": {"text": {"type": "string"}}}
    off = compose_effective_schema(base, [(_traced("notes", text, on=False), ["y", "notes"], {})])
    on = compose_effective_schema(base, [(_traced("notes", text), ["y", "notes"], {})])
    assert _reasons(base, on) == []
    assert _reasons(off, on) == []


@pytest.mark.parametrize(
    "fragment",
    [
        {"contains": _HELD},
        {"contains": {"$ref": "#/$defs/held"}, "$defs": {"held": _HELD}},
        {"contains": {"$ref": "#/shared/held"}, "shared": {"held": _HELD}, "default": [{"properties": "none"}]},
    ],
    ids=["its asked-for item", "a definition that item refers to", "a schema under a key of its own"],
)
def test_room_for_the_write_stamp_in_an_attachment_a_parameter_makes_a_list_is_compatible(
    fragment: dict[str, Any],
) -> None:
    fragment = {"type": {"$parameter": "kind"}, **fragment}
    parameters = {"kind": {"schema": {"type": "string"}, "default": "object"}}
    base = _state({"y": _TITLED})
    off, on = (
        compose_effective_schema(
            base, [(_traced("notes", fragment, on=on, parameters=parameters), ["y", "notes"], {"kind": "array"})]
        )
        for on in (False, True)
    )
    assert off != on
    assert _reasons(off, on) == []


def test_the_room_for_the_write_stamp_is_no_part_of_the_declared_schema_in_either_direction() -> None:
    def state(most: int) -> dict[str, Any]:
        return _state({"f": {"type": "object", "patternProperties": {"^k": {**_HELD, "maxProperties": most}}}})

    assert _reasons(state(3), inject_trace(state(2))) == ["$.f: patternProperties is changed"]
    assert _reasons(inject_trace(state(2)), state(2)) == []


_AN_OBJECT = {"type": "object"}
_LOOSENED = {
    "an object made anything": (_AN_OBJECT, {}),
    "an object made true": (_AN_OBJECT, True),
    "a list's items dropped": ({"type": "array", "items": _AN_OBJECT}, {"type": "array"}),
    "a map made a map of anything": ({"type": "object", "additionalProperties": _AN_OBJECT}, _AN_OBJECT),
    "a type dropped beside a required field": ({"type": "object", "required": ["k"]}, {"required": ["k"]}),
}


@pytest.mark.parametrize(("held", "looser"), _LOOSENED.values(), ids=_LOOSENED.keys())
@pytest.mark.parametrize(
    ("path", "was_traced"),
    [([], True), (["box"], True), (["box"], False)],
    ids=["traced at the root", "traced at a path", "tracing turned on at the path"],
)
def test_a_loosened_object_is_compatible_under_tracing(
    held: Any, looser: Any, path: list[str], was_traced: bool
) -> None:
    def composed(field: Any, on: bool) -> dict[str, Any]:
        base, fragment = (_state({}), _state({"f": field})) if path else (_state({"f": field}), _TITLED)
        return compose_effective_schema(base, [(_traced("notes", fragment, on=on), path, {})])

    assert _reasons(composed(held, was_traced), composed(looser, True)) == []


def test_two_spellings_of_one_reference_are_compared_as_one() -> None:
    def state(ref: str) -> dict[str, Any]:
        return _state({"f": {"not": {"$ref": ref}}}, **{"$defs": {"a b": {"type": "string"}}})

    assert _reasons(state("#/$defs/a%20b"), state("#/$defs/a b")) == []


# Each keyword the stamp's room touches, in the forms a person may declare it: left out, empty, and holding
# something; the empty form of one that takes a value is left out.
_ROOM_KEYWORDS: dict[str, list[dict[str, Any]]] = {
    "properties": [{}, {"properties": {}}, {"properties": {"a": {"type": "string"}}}],
    "dependentSchemas": [{}, {"dependentSchemas": {}}, {"dependentSchemas": {"a": {"required": ["b"]}}}],
    "minProperties": [{}, {"minProperties": 0}, {"minProperties": 1}, {"minProperties": 1, "dependentSchemas": {}}],
    "maxProperties": [{}, {"maxProperties": 2}, {"maxProperties": 2, "allOf": [{"required": ["a"]}]}],
    "patternProperties": [
        {},
        {"patternProperties": {"^[a-z_]+$": {"type": "integer"}}},
        {"patternProperties": {"(?i)^[A-Z_]+$": {"type": "integer"}}},
    ],
    "propertyNames": [{}, {"propertyNames": {"pattern": "^[a-z]+$"}}],
}

# Where the comparison reads a node's keywords: as an object, beside a lone reference, beside a union, inside not.
_HOLDERS: dict[str, Any] = {
    "an object": lambda node: {"type": "object", **node},
    "beside a lone reference": lambda node: {"$ref": "#/$defs/P", **node},
    "beside a union": lambda node: {"type": "object", "anyOf": [{"required": ["a"]}, {"required": ["b"]}], **node},
    "inside not": lambda node: {"not": {"type": "object", **node}},
}
_DEFS = {"$defs": {"P": {"type": "object", "properties": {"a": {"type": "string"}}}}}


@pytest.mark.parametrize("holder", _HOLDERS.values(), ids=_HOLDERS.keys())
@pytest.mark.parametrize("evaluated", [False, True], ids=["", "beside unevaluatedProperties"])
@pytest.mark.parametrize("forms", _ROOM_KEYWORDS.values(), ids=_ROOM_KEYWORDS.keys())
def test_traced_and_untraced_schemas_are_compared_alike(
    forms: list[dict[str, Any]], evaluated: bool, holder: Any
) -> None:
    def state(form: dict[str, Any]) -> dict[str, Any]:
        node = {**form, "unevaluatedProperties": False} if evaluated else form
        return _state({"f": holder(node)}, **_DEFS)

    declared = [state(form) for form in forms]
    for schema in declared:
        validate_schema(schema)
    traced = [inject_trace(schema) for schema in declared]
    for old, new in itertools.product(range(len(forms)), repeat=2):
        untraced = narrowing_reasons(declared[old], declared[new])
        assert narrowing_reasons(traced[old], traced[new]) == untraced, (forms[old], forms[new], "both traced")
        assert narrowing_reasons(declared[old], traced[new]) == untraced, (forms[old], forms[new], "turned on")
        assert narrowing_reasons(traced[old], declared[new]) == untraced, (forms[old], forms[new], "turned off")


_AT_DEFAULT = {
    "properties {}": ({"type": "object"}, {"properties": {}}),
    "dependentSchemas {}": ({"type": "object"}, {"dependentSchemas": {}}),
    "required []": ({"type": "object"}, {"required": []}),
    "required [] beside a reference": ({"$ref": "#/$defs/P"}, {"required": []}),
    "required [] beside a union": ({"anyOf": [{"type": "string"}, {"type": "object"}]}, {"required": []}),
    "minProperties 0": ({"type": "object"}, {"minProperties": 0}),
    "minLength 0": ({"type": "string"}, {"minLength": 0}),
    "minItems 0": ({"type": "array"}, {"minItems": 0}),
    "uniqueItems false": ({"type": "array"}, {"uniqueItems": False}),
    "minContains 1": ({"type": "array", "contains": {"type": "string"}}, {"minContains": 1}),
}


@pytest.mark.parametrize(("base", "default"), _AT_DEFAULT.values(), ids=_AT_DEFAULT.keys())
@pytest.mark.parametrize(
    "holder",
    [lambda s: s, lambda s: {"not": s}, lambda s: {"anyOf": [s, {"type": "null"}]}],
    ids=["as the field", "inside not", "as a branch"],
)
def test_a_keyword_at_what_leaving_it_out_means_is_compared_as_left_out(
    base: dict[str, Any], default: dict[str, Any], holder: Any
) -> None:
    without = _state({"f": holder(base)}, **_DEFS)
    with_default = _state({"f": holder({**base, **default})}, **_DEFS)
    assert _reasons(without, with_default) == []
    assert _reasons(with_default, without) == []


def test_a_dependent_schema_taken_out_beside_unevaluated_properties_is_told_by_what_it_evaluated() -> None:
    def field(**dependent: Any) -> dict[str, Any]:
        node = {"type": "object", "properties": {"a": {}, "b": {}}, "unevaluatedProperties": False}
        return _state({"f": {**node, "dependentSchemas": {"a": dependent}} if dependent else node})

    assert _reasons(field(required=["b"]), field()) == []
    assert _reasons(field(properties={"c": {}}), field()) == ["$.f.c: the field is removed"]


def test_the_most_properties_of_an_object_with_room_for_the_stamp_are_compared_as_declared() -> None:
    def state(**most: int) -> dict[str, Any]:
        return inject_trace(_state({"f": {"type": "object", **most}}))

    assert _reasons(state(maxProperties=2), state(maxProperties=3)) == []
    assert _reasons(state(maxProperties=2), state()) == []
    assert _reasons(state(maxProperties=3), state(maxProperties=2)) == ["$.f: maxProperties is tightened from 3 to 2"]
    assert _reasons(state(), state(maxProperties=2)) == ["$.f: maxProperties 2 is added"]
