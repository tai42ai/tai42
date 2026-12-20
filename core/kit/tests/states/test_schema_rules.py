"""The rules a state's schema document must meet: what ``validate_schema`` refuses and accepts."""

from __future__ import annotations

import re

import pytest
from tai42_contract.states.errors import SchemaValidationError

from tai42_kit.states.schema_rules import validate_schema

from ._schema_refusals import APPLICATOR, CORE, M20, meta_schema_id_taken, not_an_index

_NOT_FETCHED = "it names a schema outside this one, and no schema is fetched"


def test_validate_schema_shape_refusals() -> None:
    with pytest.raises(SchemaValidationError, match="must be a JSON object"):
        validate_schema("nope")
    with pytest.raises(SchemaValidationError, match='"type": "object"'):
        validate_schema({"type": "string"})
    with pytest.raises(SchemaValidationError, match='"type": "object"'):
        validate_schema({})
    with pytest.raises(SchemaValidationError, match="property 'n' breaks the JSON Schema rules: 123 is not valid"):
        validate_schema({"type": "object", "properties": {"n": {"type": 123}}})


def test_validate_schema_accepts_resolvable_local_refs() -> None:
    validate_schema(
        {
            "type": "object",
            "properties": {"a": {"$ref": "#/$defs/x"}, "b": {"$ref": "#"}, "c": {"$ref": "#/allOf/0"}},
            "allOf": [{"title": "t"}],
            "$defs": {"x": {"type": "integer"}},
        }
    )
    # a #anchor that resolves (nested inside a list, exercising the list-walk)
    validate_schema(
        {
            "type": "object",
            "properties": {"a": {"$ref": "#named"}},
            "allOf": [{"$anchor": "named", "type": "object"}],
        }
    )


def test_validate_schema_percent_decodes_refs() -> None:
    # RFC 6901 §6: a URI-fragment pointer is percent-decoded WHOLE, then split on "/", then
    # ~1/~0-unescaped — matching jsonschema's resolver, so this syntax pre-check accepts
    # exactly what validate_document later resolves. "%20" decodes to a space in the key.
    validate_schema(
        {
            "type": "object",
            "properties": {"a": {"$ref": "#/$defs/a%20b"}},
            "$defs": {"a b": {"type": "integer"}},
        }
    )
    # A key that literally contains "/" is named with ~1 (RFC 6901), never %2F: %2F decodes
    # to a separator before the split, so only #/$defs/a~1b reaches the key "a/b".
    validate_schema(
        {
            "type": "object",
            "properties": {"a": {"$ref": "#/$defs/a~1b"}},
            "$defs": {"a/b": {"type": "integer"}},
        }
    )
    # %2F decodes to a separator before the split, so it can never name a key holding "/".
    with pytest.raises(SchemaValidationError, match="does not resolve"):
        validate_schema(
            {
                "type": "object",
                "properties": {"a": {"$ref": "#/$defs/a%2Fb"}},
                "$defs": {"a/b": {"type": "integer"}},
            }
        )
    # A percent-encoded ref that names no key is still refused loudly.
    with pytest.raises(SchemaValidationError, match="does not resolve"):
        validate_schema(
            {
                "type": "object",
                "properties": {"a": {"$ref": "#/$defs/x%20y"}},
                "$defs": {"a b": {"type": "integer"}},
            }
        )


def test_validate_schema_ref_refusals() -> None:
    with pytest.raises(SchemaValidationError, match=_NOT_FETCHED):
        validate_schema({"type": "object", "properties": {"a": {"$ref": "http://x/y"}}})
    with pytest.raises(SchemaValidationError, match="does not resolve"):
        validate_schema({"type": "object", "properties": {"a": {"$ref": "#/$defs/missing"}}})
    with pytest.raises(SchemaValidationError, match="no \\$anchor"):
        validate_schema({"type": "object", "properties": {"a": {"$ref": "#absent"}}})
    with pytest.raises(SchemaValidationError, match="dynamicRef"):
        validate_schema({"type": "object", "properties": {"x": {"type": "string"}}, "allOf": [{"$dynamicRef": "#m"}]})


def test_validate_schema_refuses_an_id_below_the_root() -> None:
    with pytest.raises(SchemaValidationError, match="below the root is not allowed: the schema is one resource"):
        validate_schema({"type": "object", "properties": {"a": {"$id": "urn:example:a", "type": "string"}}})


def test_validate_schema_accepts_an_id_at_the_root() -> None:
    validate_schema({"$id": "urn:example:root", "type": "object", "properties": {"a": {"type": "string"}}})


def test_validate_schema_accepts_a_field_named_like_a_keyword() -> None:
    # A property NAMED ``$id`` or ``$anchor`` is a field, not the keyword: its value is a subschema.
    validate_schema({"type": "object", "properties": {"$id": {"type": "string"}, "$anchor": {"type": "string"}}})


def test_validate_schema_refuses_a_duplicate_anchor() -> None:
    with pytest.raises(
        SchemaValidationError, match=re.escape("is declared more than once, so '#t' could resolve to either")
    ):
        validate_schema(
            {
                "type": "object",
                "properties": {"a": {"$ref": "#t"}},
                "$defs": {"x": {"$anchor": "t", "type": "string"}, "y": {"$anchor": "t", "type": "integer"}},
            }
        )


@pytest.mark.parametrize("keyword", ["default", "examples", "const"])
def test_validate_schema_accepts_an_id_inside_data_keywords(keyword: str) -> None:
    # ``default`` / ``examples`` / ``const`` hold instance DATA, never a subschema: a ``$id`` there is a value.
    value = [{"$id": "a1"}] if keyword == "examples" else {"$id": "a1"}
    validate_schema({"type": "object", "properties": {"x": {"type": "object", keyword: value}}})


def test_validate_schema_accepts_repeated_anchor_values_inside_enum() -> None:
    validate_schema({"type": "object", "properties": {"x": {"enum": [{"$anchor": "k"}, {"$anchor": "k"}]}}})


def test_validate_schema_accepts_a_ref_shaped_value_inside_const() -> None:
    validate_schema({"type": "object", "properties": {"x": {"const": {"$ref": "#/nope"}}}})


def test_validate_schema_refuses_an_anchor_name_shared_with_a_dynamic_anchor() -> None:
    with pytest.raises(
        SchemaValidationError, match=re.escape("is declared more than once, so '#t' could resolve to either")
    ):
        validate_schema(
            {
                "type": "object",
                "properties": {"a": {"$ref": "#t"}},
                "$defs": {"x": {"$anchor": "t", "type": "string"}, "y": {"$dynamicAnchor": "t", "type": "integer"}},
            }
        )


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"v": {"$ref": "#/$defs/x"}}, "$defs": {"x": {"$ref": "#/$defs/x"}}},
        {"type": "object", "properties": {"a": {"type": "string"}}, "$ref": "#"},
        {
            "type": "object",
            "properties": {"v": {"$ref": "#/$defs/x"}},
            "$defs": {"x": {"$ref": "#/$defs/y"}, "y": {"allOf": [{"$ref": "#/$defs/x"}]}},
        },
        {
            "type": "object",
            "properties": {"v": {"$ref": "#a"}},
            "$defs": {"x": {"$anchor": "a", "not": {"$ref": "#a"}}},
        },
    ],
)
def test_validate_schema_refuses_a_ref_cycle_that_never_descends(schema: dict) -> None:
    with pytest.raises(SchemaValidationError, match="cycle"):
        validate_schema(schema)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"a": {"type": "string"}}, "if": {"$ref": "#"}},
        {"type": "object", "properties": {"a": {"type": "string"}}, "if": True, "then": {"$ref": "#"}},
        {"type": "object", "properties": {"a": {"type": "string"}}, "if": False, "else": {"$ref": "#"}},
        {"type": "object", "properties": {"a": {"type": "string"}}, "anyOf": [True, {"$ref": "#"}]},
        {"type": "object", "properties": {"a": {"type": "string"}}, "oneOf": [{"$ref": "#"}]},
        {"type": "object", "properties": {"a": {"type": "string"}}, "dependentSchemas": {"a": {"$ref": "#"}}},
    ],
)
def test_validate_schema_refuses_a_cycle_through_every_same_instance_applicator(schema: dict) -> None:
    with pytest.raises(
        SchemaValidationError, match="forms a cycle of references that never descends into the instance"
    ):
        validate_schema(schema)


@pytest.mark.parametrize(
    "dialect", ["https://json-schema.org/draft/2020-12/schema", "https://json-schema.org/draft/2020-12/schema#"]
)
def test_validate_schema_accepts_an_explicit_draft_2020_12_dialect(dialect: str) -> None:
    validate_schema({"$schema": dialect, "type": "object", "properties": {"a": {"$schema": dialect}}})


def test_validate_schema_accepts_an_object_with_no_property() -> None:
    validate_schema({"type": "object"})
    validate_schema({"type": "object", "properties": {}})


def test_validate_schema_refuses_a_ref_to_an_anchor_that_only_appears_as_data() -> None:
    schema = {"type": "object", "properties": {"x": {"$ref": "#k"}, "y": {"const": {"$anchor": "k"}}}}
    with pytest.raises(SchemaValidationError, match="does not resolve"):
        validate_schema(schema)


def test_validate_schema_resolves_a_plain_ref_to_a_dynamic_anchor() -> None:
    validate_schema(
        {
            "type": "object",
            "properties": {"x": {"$ref": "#q"}},
            "$defs": {"d": {"$dynamicAnchor": "q", "type": "string"}},
        }
    )


def test_validate_schema_refuses_a_duplicate_dynamic_anchor() -> None:
    schema = {
        "type": "object",
        "properties": {"a": {"$dynamicAnchor": "t", "type": "string"}, "b": {"$dynamicAnchor": "t", "type": "integer"}},
    }
    with pytest.raises(
        SchemaValidationError, match=re.escape("is declared more than once, so '#t' could resolve to either")
    ):
        validate_schema(schema)


def _through_unknown_keyword(inner: dict) -> dict:
    """A schema whose field refs a node kept under an unknown keyword, which then carries ``inner``."""
    return {"type": "object", "properties": {"a": {"$ref": "#/x/t"}}, "x": {"t": inner}}


@pytest.mark.parametrize(
    ("schema", "match"),
    [
        (_through_unknown_keyword({"$ref": "#/nowhere"}), "does not resolve"),
        (
            {
                "type": "object",
                "properties": {"a": {"$ref": "#/properties/b/default"}, "b": {"default": {"$ref": "#/nowhere"}}},
            },
            "does not resolve",
        ),
        (_through_unknown_keyword({"$dynamicRef": "#foo"}), "dynamicRef"),
        (
            _through_unknown_keyword({"$ref": "https://example.com/s"}),
            _NOT_FETCHED,
        ),
        (
            _through_unknown_keyword({"$id": "https://other/", "type": "string"}),
            "below the root is not allowed: the schema is one resource",
        ),
        (_through_unknown_keyword({"$ref": "#nope"}), "does not resolve"),
        (_through_unknown_keyword({"type": 123}), "at x/t/type: 123 is not valid"),
        (
            {"type": "object", "properties": {"a": {"$ref": "#/required"}}, "required": ["a"]},
            "points at a value that is not a schema",
        ),
    ],
)
def test_validate_schema_checks_every_node_a_pointer_ref_reaches(schema: dict, match: str) -> None:
    # jsonschema evaluates a pointer ref's target as a schema wherever it sits (under an unknown or
    # a data keyword too), so the declaration rules hold for it and everything it reaches.
    with pytest.raises(SchemaValidationError, match=match):
        validate_schema(schema)


def test_validate_schema_accepts_a_well_formed_pointer_target_under_an_unknown_keyword() -> None:
    validate_schema(_through_unknown_keyword({"type": "string"}))


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"a": {"type": "string"}}, "then": {"$ref": "#"}},
        {"type": "object", "properties": {"a": {"type": "string"}}, "else": {"$ref": "#"}},
        {"type": "object", "properties": {"a": {"type": "string"}}, "$defs": {"x": {"$ref": "#/$defs/x"}}},
    ],
)
def test_validate_schema_accepts_a_cycle_validation_never_evaluates(schema: dict) -> None:
    # ``then`` / ``else`` without ``if`` and a definition no reference reaches are never evaluated.
    validate_schema(schema)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"n": {"type": "integer"}, "kids": {"type": "array", "items": {"$ref": "#"}}}},
        {
            "type": "object",
            "properties": {"n": {"type": "integer"}, "kids": {"contains": {"$ref": "#"}, "minContains": 0}},
        },
        {
            "type": "object",
            "properties": {"m": {"$ref": "#/$defs/s"}},
            "$defs": {"s": {"type": ["object", "string"], "maxLength": 3, "propertyNames": {"$ref": "#/$defs/s"}}},
        },
        {"type": "object", "properties": {"n": {"type": "integer"}}, "unevaluatedProperties": {"$ref": "#"}},
    ],
)
def test_validate_schema_accepts_recursion_into_child_instances(schema: dict) -> None:
    validate_schema(schema)


@pytest.mark.parametrize("segment", ["\u2460", "\uff11", "-1", "+1", "01"])
def test_validate_schema_refuses_a_pointer_segment_that_is_not_an_array_index(segment: str) -> None:
    ref = f"#/allOf/{segment}"
    schema = {"type": "object", "properties": {"x": {"$ref": ref}}, "allOf": [{}, {}]}
    refusal = re.escape(f"state schema property 'x' breaks the JSON Schema rules: {not_an_index(ref, segment)}")
    with pytest.raises(SchemaValidationError, match=refusal):
        validate_schema(schema)


def test_validate_schema_accepts_a_recursive_data_schema() -> None:
    validate_schema({"type": "object", "properties": {"n": {"type": "integer"}, "child": {"$ref": "#"}}})


def test_validate_schema_counts_only_registered_anchors_for_uniqueness() -> None:
    # ``x`` sits under an unknown keyword: only ``b``'s anchor is registered, so ``#t`` is unambiguous.
    validate_schema(
        {
            "type": "object",
            "properties": {"a": {"$ref": "#/x"}, "b": {"$anchor": "t", "type": "string"}, "c": {"$ref": "#t"}},
            "x": {"$anchor": "t", "type": "integer"},
        }
    )


_DRAFT_07 = "http://json-schema.org/draft-07/schema#"


@pytest.mark.parametrize(
    "schema",
    [
        {
            "type": "object",
            "properties": {"a": {"$schema": _DRAFT_07, "type": "object", "dependencies": {"x": {"$ref": "#"}}}},
        },
        {"$schema": _DRAFT_07, "type": "object", "properties": {"a": {"type": "string"}}},
        {"type": "object", "properties": {"a": {"$ref": "#/x/t"}}, "x": {"t": {"$schema": _DRAFT_07}}},
    ],
)
def test_validate_schema_refuses_a_schema_dialect_other_than_draft_2020_12(schema: dict) -> None:
    with pytest.raises(SchemaValidationError, match="is not supported — the schema is one draft 2020-12 document"):
        validate_schema(schema)


def _reached_by_every_reference_form(target: dict) -> list[dict]:
    # ``target`` under an unknown keyword, reached by a pointer, by an absolute reference under the
    # root's ``$id`` and by a reference relative to it.
    return [
        {"type": "object", "properties": {"a": {"$ref": "#/x"}}, "x": target},
        {"$id": "https://e.com/s", "type": "object", "properties": {"a": {"$ref": "https://e.com/s#/x"}}, "x": target},
        {"$id": "https://e.com/s", "type": "object", "properties": {"a": {"$ref": "s#/x"}}, "x": target},
    ]


@pytest.mark.parametrize(
    ("schema", "match"),
    [
        *(
            (schema, "dynamicRef is not supported")
            for schema in _reached_by_every_reference_form({"$dynamicRef": "#/$defs/d"})
        ),
        *((schema, "draft 2020-12 document") for schema in _reached_by_every_reference_form({"$schema": _DRAFT_07})),
    ],
    ids=[f"{rule}-{form}" for rule in ("dynamic-ref", "dialect") for form in ("pointer", "absolute", "relative")],
)
def test_validate_schema_holds_the_dialect_rules_at_every_reference_form(schema: dict, match: str) -> None:
    with pytest.raises(SchemaValidationError, match=match):
        validate_schema({**schema, "$defs": {"d": {"type": "string"}}})


_REENTRY = (
    "at $defs/x/$dynamicAnchor: $dynamicAnchor 'meta' below the root is not allowed when the schema has an $id "
    "and refers into a JSON Schema meta-schema: the meta-schema's $dynamicRef '#meta' would re-enter the schema "
    "here and resolve its references against the meta-schema — rename the anchor"
)


def _meta_property(**root: object) -> dict:
    # A property checked against the draft 2020-12 meta-schema beside a ``$dynamicAnchor`` named as
    # the meta-schema's own, below the root.
    return {
        **root,
        "type": "object",
        "properties": {"m": {"$ref": M20}},
        "$defs": {"x": {"$dynamicAnchor": "meta", "$ref": "#/$defs/y"}, "y": {"type": "object"}},
    }


def test_validate_schema_refuses_a_dynamic_anchor_a_meta_schema_would_re_enter() -> None:
    with pytest.raises(SchemaValidationError, match=re.escape(_REENTRY)):
        validate_schema(_meta_property(**{"$id": "https://e.com/s"}))


_ENTERED = (
    "at $defs/x/$dynamicAnchor: $dynamicAnchor 'meta' below the root is not allowed when the schema has an $id "
    "and refers into a JSON Schema meta-schema: {keyword} 'https://json-schema.org/draft/2020-12/schema#meta' "
    "names the meta-schema's $dynamicAnchor 'meta', which would re-enter the schema here and resolve its "
    "references against the meta-schema — rename the anchor"
)


@pytest.mark.parametrize(
    "defs",
    [
        {"x": {"$dynamicAnchor": "meta", "$ref": "#/$defs/y"}, "y": {"type": "object"}},
        {"x": {"$dynamicAnchor": "meta", "type": "object"}},
    ],
    ids=["anchor-with-a-reference", "anchor-without-references"],
)
@pytest.mark.parametrize("keyword", ["$ref", "$dynamicRef"])
def test_validate_schema_refuses_a_reference_entering_a_meta_schema_s_dynamic_anchor(keyword: str, defs: dict) -> None:
    schema = {"$id": "https://e.com/s", "type": "object", "properties": {"m": {keyword: f"{M20}#meta"}}, "$defs": defs}
    with pytest.raises(SchemaValidationError, match=re.escape(_ENTERED.format(keyword=keyword))):
        validate_schema(schema)


def test_validate_schema_accepts_a_meta_schema_reference_beside_that_anchor_without_a_root_id() -> None:
    validate_schema(_meta_property())


@pytest.mark.parametrize("uri", [CORE, APPLICATOR, M20, f"{M20}#"])
def test_validate_schema_refuses_a_root_id_naming_a_meta_schema(uri: str) -> None:
    with pytest.raises(SchemaValidationError, match=re.escape(meta_schema_id_taken(uri))):
        validate_schema({"$id": uri, "type": "object", "properties": {"m": {"$ref": M20}}})


def test_validate_schema_accepts_a_pointer_into_a_meta_schema_subschema_binding_no_dynamic_name() -> None:
    validate_schema(
        {
            "$id": "https://e.com/s",
            "type": "object",
            "properties": {"m": {"$ref": f"{CORE}#/$defs/anchorString"}},
            "$defs": {"x": {"$dynamicAnchor": "meta", "$ref": "#/$defs/y"}, "y": {"type": "object"}},
        }
    )


@pytest.mark.parametrize(
    ("subschema", "message"),
    [
        # ``check_schema`` passes both, yet a validator cannot use them: the keys of
        # ``patternProperties`` joined with ``|`` (as ``additionalProperties`` matches them) do not
        # compile, and a ``NaN`` bound compares false against every number, so it never applies.
        pytest.param(
            {"type": "object", "patternProperties": {"x": {}, "(?i)y": {}}, "additionalProperties": False},
            "breaks the JSON Schema rules: the keys joined with '|', which additionalProperties matches every other "
            "key against, do not compile",
            id="joined-pattern-keys",
        ),
        pytest.param({"type": "number", "maximum": float("nan")}, "that is not a finite number (nan)", id="nan-bound"),
    ],
)
def test_validate_schema_refuses_a_schema_a_validator_cannot_use(subschema: dict, message: str) -> None:
    with pytest.raises(SchemaValidationError, match=re.escape("state schema property 'a' ")) as raised:
        validate_schema({"type": "object", "properties": {"a": subschema}})
    assert message in str(raised.value)
