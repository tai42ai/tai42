"""The shapes a tool's input schema can state one leaf in, for the readers of what a schema says of a place."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

_TEXT = {"type": "string"}
_ONE_OF_THEM = [{"required": ["key"]}, {"required": ["user"]}]
_SOME_OR_NONE = [{"minItems": 1}, {"maxItems": 0}]


def _field(schema: dict[str, Any], **root: Any) -> dict[str, Any]:
    """An input schema whose one argument ``auth`` is ``schema``."""
    return {"type": "object", "properties": {"auth": schema}, **root}


def _in_field(value: Any) -> dict[str, Any]:
    return {"auth": {"key": value}}


def _in_list(value: Any) -> dict[str, Any]:
    return {"auth": [value]}


def _in_root(value: Any) -> dict[str, Any]:
    return {"key": value}


type _Shape = tuple[Callable[[dict[str, Any]], dict[str, Any]], Callable[[Any], dict[str, Any]]]

_SHAPES: dict[str, _Shape] = {
    "fields-beside-any-of": (
        lambda leaf: _field(
            {"type": "object", "properties": {"key": leaf, "user": _TEXT}, "anyOf": _ONE_OF_THEM},
        ),
        _in_field,
    ),
    "fields-beside-one-of-in-an-optional": (
        lambda leaf: _field(
            {"anyOf": [{"$ref": "#/$defs/Auth"}, {"type": "null"}]},
            **{"$defs": {"Auth": {"type": "object", "properties": {"key": leaf}, "oneOf": _ONE_OF_THEM}}},
        ),
        _in_field,
    ),
    "fields-beside-all-of": (
        lambda leaf: _field({"type": "object", "properties": {"key": leaf}, "allOf": [{"minProperties": 1}]}),
        _in_field,
    ),
    "fields-beside-a-reference": (
        lambda leaf: _field(
            {"$ref": "#/$defs/Open", "properties": {"key": leaf}}, **{"$defs": {"Open": {"type": "object"}}}
        ),
        _in_field,
    ),
    "other-fields-beside-any-of": (
        lambda leaf: _field({"type": "object", "additionalProperties": leaf, "anyOf": _ONE_OF_THEM}),
        _in_field,
    ),
    "items-beside-any-of": (
        lambda leaf: _field({"type": "array", "items": leaf, "anyOf": _SOME_OR_NONE}),
        _in_list,
    ),
    "prefix-items-beside-any-of": (
        lambda leaf: _field({"type": "array", "prefixItems": [leaf], "items": False, "anyOf": _SOME_OR_NONE}),
        _in_list,
    ),
    "fields-named-by-a-pattern": (
        lambda leaf: _field({"type": "object", "patternProperties": {"^x": True, "^k": leaf}}),
        _in_field,
    ),
    "fields-named-by-a-pattern-beside-any-of": (
        lambda leaf: _field({"type": "object", "patternProperties": {"^k": leaf}, "anyOf": _ONE_OF_THEM}),
        _in_field,
    ),
    "a-declared-field-a-pattern-names-too": (
        lambda leaf: _field(
            {"type": "object", "properties": {"key": {"title": "Key"}}, "patternProperties": {"^k": leaf}}
        ),
        _in_field,
    ),
    "a-pattern-of-another-regex-dialect": (
        lambda leaf: _field({"type": "object", "patternProperties": {r"^\p{L}+$": leaf}}),
        _in_field,
    ),
    "a-field-the-first-member-of-all-of-states": (
        lambda leaf: _field(
            {"allOf": [{"type": "object", "properties": {"key": leaf}}, {"properties": {"key": {"minLength": 1}}}]}
        ),
        _in_field,
    ),
    "a-field-the-last-member-of-all-of-states": (
        lambda leaf: _field(
            {"allOf": [{"type": "object", "properties": {"key": {"minLength": 1}}}, {"properties": {"key": leaf}}]}
        ),
        _in_field,
    ),
    "a-choice-beside-another-in-all-of": (
        lambda leaf: _field(
            {
                "allOf": [
                    {"anyOf": [{"type": "object", "properties": {"key": leaf}}, {"type": "null"}]},
                    {"anyOf": _ONE_OF_THEM},
                ]
            }
        ),
        _in_field,
    ),
    "a-reference-into-a-list": (
        lambda leaf: {
            "type": "object",
            "properties": {"first": {"anyOf": [leaf, {"type": "null"}]}, "key": {"$ref": "#/properties/first/anyOf/0"}},
        },
        _in_root,
    ),
    "root-any-of": (
        lambda leaf: {"type": "object", "anyOf": [{"properties": {"key": leaf}}, {"properties": {"user": _TEXT}}]},
        _in_root,
    ),
    "root-all-of": (
        lambda leaf: {"type": "object", "allOf": [{"properties": {"key": leaf}}]},
        _in_root,
    ),
    "root-reference": (
        lambda leaf: {
            "$ref": "#/$defs/Arguments",
            "$defs": {"Arguments": {"type": "object", "properties": {"key": leaf}}},
        },
        _in_root,
    ),
    "root-fields-named-by-a-pattern": (
        lambda leaf: {"type": "object", "patternProperties": {"^k": leaf}},
        _in_root,
    ),
}

#: Each shape as ``(schema_of, values_of)``: the input schema stating a leaf, and the arguments holding a value there.
LEAF_SHAPES = [pytest.param(*shape, id=name) for name, shape in _SHAPES.items()]


class CountedSchema(dict[str, Any]):
    """A schema that counts how often a keyword of it is asked for."""

    asked = 0

    def get(self, key: str, default: Any = None) -> Any:
        self.asked += 1
        return super().get(key, default)


def nested(leaf: Any, depth: int) -> dict[str, Any]:
    """Arguments ``depth`` keys deep, no two alike, holding ``leaf`` at every level."""
    value = {"leaf": leaf}
    for level in range(depth):
        value = {"leaf": leaf, f"key-{level}": value}
    return {"tree": value}


def nested_schema(leaf: dict[str, Any]) -> tuple[dict[str, Any], CountedSchema]:
    """An input schema whose argument ``tree`` is ``leaf`` or keys to more of itself, and its part every key reads."""
    keys = CountedSchema({"type": "object", "additionalProperties": {"$ref": "#/$defs/Tree"}})
    return {
        "type": "object",
        "properties": {"tree": {"$ref": "#/$defs/Tree"}},
        "$defs": {"Tree": {"anyOf": [leaf, keys]}},
    }, keys
