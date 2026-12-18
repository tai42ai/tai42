"""Which schema changes narrow what a record may hold, and the place each refusal names."""

from __future__ import annotations

import copy
import json
from time import perf_counter
from typing import Any

import pytest
from tai42_contract.states.errors import SchemaValidationError

from tai42_skeleton.states.compatibility import narrowing_reasons
from tai42_skeleton.states.schema import validate_schema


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

    started = perf_counter()
    assert _reasons(models(), models(added={"type": "string"})) == []
    assert perf_counter() - started < 2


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
