"""``to_portable_schema`` / ``check_native_representable`` — the native-portable rewrite.

A synthetic nested schema (objects, arrays of objects, many nullable ``type`` arrays,
enums, a ``$defs`` reference; no business words) is rewritten so no list-valued
``type`` survives, each nullable array becomes an ``anyOf`` of single-type members
carrying their own keywords, and ``$defs`` is recursed — all WITHOUT changing the set
of instances the schema accepts (validation equivalence over a corpus). A type-less
node raises; a map object is reported non-representable; the Anthropic transform
accepts the portable form (oracle).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import anthropic.lib._parse._transform as transform
import pytest

from tai42_kit.utils.data.json_schema_util import (
    JsonSchemaValidationError,
    NonPortableSchemaError,
    adapt_native_schema,
    check_native_representable,
    find_ref_cycle,
    iter_schema_nodes,
    native_representability_reason,
    to_portable_schema,
    validate_against_json_schema,
)


def _turn_intake_schema() -> dict[str, Any]:
    """A ``TurnIntake``-shaped schema: 35 nullable type arrays, nested objects/arrays, enums, a $ref."""
    nullable_ints = {f"field_{index:02d}": {"type": ["integer", "null"], "minimum": 0} for index in range(33)}
    return {
        "title": "TurnIntake",
        "type": "object",
        "properties": {
            **nullable_ints,
            "label": {"type": ["string", "null"], "enum": ["alpha", "beta", None]},
            "score": {"type": ["number", "null"]},
            "status": {"enum": ["open", "closed"]},
            "detail": {
                "type": "object",
                "title": "Detail",
                "properties": {"note": {"type": ["string", "null"], "maxLength": 20}},
            },
            "items": {"type": "array", "items": {"$ref": "#/$defs/Entry"}},
        },
        "required": ["status"],
        "$defs": {
            "Entry": {
                "type": "object",
                "title": "Entry",
                "properties": {"n": {"type": ["integer", "null"]}},
            }
        },
    }


def _walk(node: Any) -> Iterator[dict[str, Any]]:
    """Every dict node in a schema tree."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def test_no_list_valued_type_survives() -> None:
    portable = to_portable_schema(_turn_intake_schema())
    offenders = [node for node in _walk(portable) if isinstance(node.get("type"), list)]
    assert offenders == [], offenders


def test_each_nullable_array_becomes_anyof_with_per_member_keywords() -> None:
    portable = to_portable_schema(_turn_intake_schema())
    field = portable["properties"]["field_00"]
    assert "type" not in field
    assert "anyOf" in field
    members = field["anyOf"]
    assert {member["type"] for member in members} == {"integer", "null"}
    integer_member = next(member for member in members if member["type"] == "integer")
    # The integer member keeps its own numeric keyword; the null member is the bare node.
    assert integer_member["minimum"] == 0
    assert {"type": "null"} in members


def test_defs_are_recursed() -> None:
    portable = to_portable_schema(_turn_intake_schema())
    entry = portable["$defs"]["Entry"]["properties"]["n"]
    assert "anyOf" in entry
    assert not isinstance(entry.get("type"), list)


def test_type_less_enum_and_const_infer_their_type() -> None:
    portable = to_portable_schema(_turn_intake_schema())
    status = portable["properties"]["status"]
    assert status["type"] == "string"
    assert status["enum"] == ["open", "closed"]

    const_portable = to_portable_schema({"title": "C", "const": 7})
    assert const_portable["type"] == "integer"
    assert const_portable["enum"] == [7]


_CORPUS: list[dict[str, Any]] = [
    {"status": "open"},
    {"status": "closed", "field_00": 5, "label": "alpha", "score": 1.5},
    {"status": "open", "label": None, "score": None},
    {"status": "open", "detail": {"note": "short"}},
    {"status": "open", "items": [{"n": 3}, {"n": None}]},
    # Non-conforming instances:
    {"status": "invalid"},  # enum violation
    {},  # missing required 'status'
    {"status": "open", "field_00": -1},  # minimum violation
    {"status": "open", "field_00": "x"},  # integer/null type violation
    {"status": "open", "label": "gamma"},  # enum (string member) violation
    {"status": "open", "detail": {"note": "this note is far too long to pass"}},  # maxLength violation
]


def _rejects(schema: dict[str, Any], instance: Any) -> bool:
    try:
        validate_against_json_schema(instance, schema)
    except JsonSchemaValidationError:
        return True
    return False


@pytest.mark.parametrize("instance", _CORPUS)
def test_validation_equivalence(instance: Any) -> None:
    original = _turn_intake_schema()
    portable = to_portable_schema(original)
    assert _rejects(original, instance) == _rejects(portable, instance), instance


def test_type_less_node_raises_naming_the_path() -> None:
    schema = {"title": "Bad", "type": "object", "properties": {"mystery": {"description": "no type at all"}}}
    with pytest.raises(NonPortableSchemaError) as excinfo:
        to_portable_schema(schema)
    assert "mystery" in excinfo.value.path


def test_map_additional_properties_is_not_representable() -> None:
    map_schema = to_portable_schema(
        {"title": "M", "type": "object", "additionalProperties": {"type": ["integer", "null"]}}
    )
    assert check_native_representable(map_schema) is False
    # A plain closed object (no schema-valued additionalProperties) is representable.
    assert check_native_representable(to_portable_schema(_turn_intake_schema())) is True


_MIXED_ENUM_SCHEMA: dict[str, Any] = {
    "title": "Split",
    "type": "object",
    "properties": {
        "talk": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"enum": [None, "id-a", "id-b"]},
                    "want": {"type": ["string", "null"]},
                },
                "required": ["id"],
            },
        }
    },
    "required": ["talk"],
}


def test_adapt_leaves_a_mixed_type_less_enum_bare() -> None:
    adapted = adapt_native_schema(_MIXED_ENUM_SCHEMA)
    id_node = adapted["properties"]["talk"]["items"]["properties"]["id"]
    # No value-preserving minimal adaptation gives a mixed enum a single type: it is left
    # unchanged — same enum value set, no type, no anyOf inflation.
    assert id_node == {"enum": [None, "id-a", "id-b"]}
    assert "type" not in id_node
    assert "anyOf" not in id_node


def test_adapt_gives_a_single_type_enum_its_type_without_wrapping() -> None:
    adapted = adapt_native_schema({"title": "S", "enum": ["open", "closed"]})
    assert adapted["type"] == "string"
    assert adapted["enum"] == ["open", "closed"]
    assert "anyOf" not in adapted


def test_adapt_turns_a_nullable_type_array_into_anyof() -> None:
    adapted = adapt_native_schema({"title": "N", "type": ["integer", "null"], "minimum": 0})
    assert "type" not in adapted
    assert "anyOf" in adapted
    assert {member["type"] for member in adapted["anyOf"]} == {"integer", "null"}
    integer_member = next(member for member in adapted["anyOf"] if member["type"] == "integer")
    assert integer_member["minimum"] == 0


_ADAPT_CORPUS: list[dict[str, Any]] = [
    {"talk": [{"id": None, "want": "x"}]},
    {"talk": [{"id": "id-a", "want": None}]},
    {"talk": [{"id": "id-b"}]},
    # Non-conforming:
    {"talk": [{"id": "not-a-member"}]},  # enum violation
    {"talk": [{"want": "x"}]},  # missing required 'id'
    {"talk": [{"id": 1}]},  # enum member-type violation
    {},  # missing required 'talk'
]


@pytest.mark.parametrize("instance", _ADAPT_CORPUS)
def test_adapt_preserves_validation(instance: Any) -> None:
    adapted = adapt_native_schema(_MIXED_ENUM_SCHEMA)
    assert _rejects(_MIXED_ENUM_SCHEMA, instance) == _rejects(adapted, instance), instance


@pytest.mark.parametrize(
    ("schema", "accepted", "rejected"),
    [
        # A typed const keeps the const, not just the type.
        ({"type": "string", "const": "a"}, ["a"], ["b", ""]),
        # A type array whose enum covers only one listed type must not widen the uncovered type.
        ({"type": ["string", "integer"], "enum": ["a", "b"]}, ["a", "b"], [7, "c"]),
        # A type array with a const keeps only the const.
        ({"type": ["string", "integer"], "const": "a"}, ["a"], [7, "b"]),
        # A nullable enum carries each type's own members faithfully.
        ({"type": ["string", "null"], "enum": ["a", None]}, ["a", None], ["b", 1]),
    ],
)
def test_adapt_preserves_const_and_partial_enum_value_sets(
    schema: dict[str, Any], accepted: list[Any], rejected: list[Any]
) -> None:
    adapted = adapt_native_schema(schema)
    for value in accepted:
        assert not _rejects(schema, value), (schema, value)
        assert not _rejects(adapted, value), (schema, value)
    for value in rejected:
        assert _rejects(schema, value), (schema, value)
        assert _rejects(adapted, value), (schema, value)


def test_adapt_drops_an_uncovered_type_array_branch() -> None:
    # The integer branch carries no value of its type, so it is not emitted — a branch with no
    # partitioned value would otherwise accept any integer, widening the schema.
    adapted = adapt_native_schema({"type": ["string", "integer"], "enum": ["a", "b"]})
    assert adapted["anyOf"] == [{"type": "string", "enum": ["a", "b"]}]


def test_adapt_keeps_a_typed_const() -> None:
    assert adapt_native_schema({"type": "string", "const": "a"}) == {"type": "string", "const": "a"}


def test_adapt_leaves_a_type_less_node_bare_for_representability_to_catch() -> None:
    # adapt_native_schema does not raise on a node with nothing to infer a type from; it
    # leaves it bare so check_native_representable reports it (the tool tier carries it).
    adapted = adapt_native_schema({"title": "Bad", "type": "object", "properties": {"mystery": {}}})
    assert adapted["properties"]["mystery"] == {}
    assert check_native_representable(adapted) is False


def test_bare_mixed_enum_is_not_representable_and_is_named() -> None:
    adapted = adapt_native_schema(_MIXED_ENUM_SCHEMA)
    assert check_native_representable(adapted) is False
    reason = native_representability_reason(adapted)
    assert reason is not None
    assert "enum" in reason
    assert "$.properties.talk.items.properties.id" in reason


def test_fully_typed_schema_is_representable() -> None:
    adapted = adapt_native_schema(_turn_intake_schema())
    assert check_native_representable(adapted) is True
    assert native_representability_reason(adapted) is None


def test_anthropic_transform_accepts_the_portable_form() -> None:
    portable = to_portable_schema(_turn_intake_schema())
    # The Anthropic native converter accepts the portable form (no assert_never on a list type).
    transform.transform_schema(portable)


@pytest.mark.parametrize("rewrite", [adapt_native_schema, to_portable_schema])
@pytest.mark.parametrize("keyword", ["$defs", "definitions"])
def test_definitions_are_carried_and_rewritten_under_both_names(rewrite: Any, keyword: str) -> None:
    rewritten = rewrite({"$ref": f"#/{keyword}/N", keyword: {"N": {"type": ["integer", "null"]}}})
    assert rewritten == {
        "$ref": f"#/{keyword}/N",
        keyword: {"N": {"anyOf": [{"type": "integer"}, {"type": "null"}]}},
    }


def test_a_recursive_definition_is_found_under_both_names() -> None:
    for keyword in ("$defs", "definitions"):
        node = {"type": "object", "properties": {"next": {"$ref": f"#/{keyword}/N"}}}
        assert find_ref_cycle({"$ref": f"#/{keyword}/N", keyword: {"N": node}}) == f"$.{keyword}.N"


@pytest.mark.parametrize("rewrite", [adapt_native_schema, to_portable_schema])
@pytest.mark.parametrize(
    ("schema", "accepted", "rejected"),
    [
        (
            {
                "type": "object",
                "properties": {"a": {"type": "string"}, "b": {"type": "integer"}},
                "anyOf": [{"type": "object", "required": ["a"]}, {"type": "object", "required": ["b"]}],
            },
            [{"a": "x"}, {"b": 1}],
            [{}, {"b": "x"}, "text"],
        ),
        (
            {
                "properties": {"a": {"type": "string"}},
                "required": ["a"],
                "allOf": [{"type": "object", "properties": {"b": {"type": "integer"}}, "required": ["b"]}],
            },
            [{"a": "x", "b": 1}],
            [{"b": 1}, {"a": "x"}],
        ),
        (
            {
                "type": ["object", "null"],
                "properties": {"a": {"type": "string"}},
                "required": ["a"],
                "oneOf": [{"type": "object"}, {"type": "null"}],
            },
            [{"a": "x"}, None],
            [{}, 1],
        ),
        (
            {
                "type": "object",
                "required": ["a"],
                "allOf": [{"$ref": "#/$defs/Base"}],
                "$defs": {"Base": {"type": "object", "properties": {"a": {"type": "string"}}}},
            },
            [{"a": "x"}],
            [{}, 1],
        ),
        (
            {"additionalProperties": False, "allOf": [{"type": "object"}]},
            [{}],
            [{"a": 1}],
        ),
        (
            {"type": "string", "maxLength": 2, "anyOf": [{"type": "string"}, {"type": "null"}]},
            ["ab"],
            ["abc", None],
        ),
        (
            {"minimum": 2, "enum": [1, 2, "a"], "anyOf": [{"type": "integer"}, {"type": "string"}]},
            [2, "a"],
            [1, 3, "b"],
        ),
        (
            {"type": ["string", "null"], "maxLength": 2, "oneOf": [{"type": "string"}, {"type": "null"}]},
            ["ab", None],
            ["abc"],
        ),
        (
            {"$ref": "#/$defs/Base", "required": ["a"], "$defs": {"Base": {"type": "object"}}},
            [{"a": 1}],
            [{}, 1],
        ),
        (
            {"$ref": "#/$defs/Text", "type": "string", "maxLength": 2, "$defs": {"Text": {"type": "string"}}},
            ["ab"],
            ["abc", 1],
        ),
        (
            {
                "$ref": "#/$defs/Any",
                "type": ["integer", "null"],
                "minimum": 2,
                "$defs": {"Any": {"anyOf": [{"type": "number"}, {"type": "null"}]}},
            },
            [2, None],
            [1, 2.5],
        ),
    ],
    ids=[
        "any-of",
        "all-of",
        "list-of-types",
        "required-alone",
        "closed-alone",
        "text",
        "no-type",
        "limited-list-of-types",
        "reference",
        "reference-of-a-type",
        "reference-of-a-list-of-types",
    ],
)
def test_what_stands_beside_a_combinator_or_a_reference_is_kept(
    rewrite: Any, schema: dict[str, Any], accepted: list[Any], rejected: list[Any]
) -> None:
    rewritten = rewrite(schema)
    assert not any(isinstance(node.get("type"), list) for node, _ in iter_schema_nodes(rewritten))
    for form in (schema, rewritten):
        assert [value for value in accepted if _rejects(form, value)] == []
        assert [value for value in rejected if not _rejects(form, value)] == []


@pytest.mark.parametrize("rewrite", [adapt_native_schema, to_portable_schema])
@pytest.mark.parametrize(
    ("schema", "accepted", "rejected"),
    [
        ({"type": "number", "enum": [1, 1.5, 2]}, [1, 1.5, 2], [9]),
        ({"type": ["number", "null"], "enum": [1, 2, None]}, [1, 2, None], [9]),
        ({"enum": [1, 1.5, 2]}, [1, 1.5, 2], [9]),
        ({"type": "integer", "enum": [1.0, 2.5]}, [1], [2]),
        ({"type": "number", "const": 1}, [1], [9]),
    ],
)
def test_a_whole_number_stays_a_choice_of_a_number_field(
    rewrite: Any, schema: dict[str, Any], accepted: list[Any], rejected: list[Any]
) -> None:
    rewritten = rewrite(schema)
    for form in (schema, rewritten):
        assert [value for value in accepted if _rejects(form, value)] == []
        assert [value for value in rejected if not _rejects(form, value)] == []
