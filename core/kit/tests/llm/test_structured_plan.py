"""``plan_structured_output`` + the provider-native binding seam.

The plan is decided from three generic inputs — the model's declared capabilities
(``profile``), the kit's provider binding, and whether the schema is representable —
with no model id or vendor name in the logic. A model declaring native output over a
bindable, representable schema takes the native tier; a model declaring none (or a
non-representable schema, or a provider with no binding) falls to the tool tier when
forced choice is allowed; a model with neither capability is refused loudly.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from typing import Any, cast

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_core.utils.json_schema import dereference_refs
from pydantic import BaseModel

from tai42_kit.llm import structured
from tai42_kit.llm.models import (
    get_llm,
    native_beside_tools_refusal,
    native_structured_output_kwargs,
    supports_native_structured_output,
)
from tai42_kit.llm.structured import (
    InvalidResponseFormatError,
    StructuredOutputPlan,
    StructuredOutputUnsupportedError,
    plan_structured_output,
)
from tai42_kit.llm.structured_rail import StructuredOutputRailMiddleware


class _Fake:
    """A duck-typed stand-in for a chat model carrying only ``profile`` and a label."""

    def __init__(self, profile: dict[str, Any] | None, model_name: str = "fake-model") -> None:
        self.profile = profile
        self.model_name = model_name


def _llm(profile: dict[str, Any] | None) -> BaseChatModel:
    return cast(BaseChatModel, _Fake(profile))


_SCHEMA = {"title": "Answer", "type": "object", "properties": {"value": {"type": ["integer", "null"]}}}
_MAP_SCHEMA = {"title": "Map", "type": "object", "additionalProperties": {"type": "integer"}}

# A schema holding a MIXED type-less enum (null plus string ids) inside an array's items, beside a
# nullable type-array — the shape the splitter builds once an item is shown; every object closes
# itself with additionalProperties:false. The openai/xai/google native binders cannot carry a
# type-less enum without inflating it into an anyOf union, so for them this schema is "not natively
# representable" and is carried by the tool tier with the authored shape; anthropic binds the
# authored schema verbatim and a plain enum (including null members) over closed objects is within
# its contract, so for anthropic the same schema is natively representable and carried unchanged.
_MIXED_ENUM_SCHEMA = {
    "title": "Split",
    "type": "object",
    "properties": {
        "talk": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"enum": [None, "id-a", "id-b", "id-c"]},
                    "want": {"type": ["string", "null"]},
                },
                "required": ["id"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["talk"],
    "additionalProperties": False,
}


def test_tool_tier_carries_a_mixed_type_less_enum_schema_unchanged() -> None:
    # openai declared, bindable, forced choice allowed; but the mixed type-less enum is not
    # representable by its generic native grammar (no value-preserving minimal adaptation gives it a
    # type), so the plan is the tool tier and the schema it validates against is the authored one.
    plan = plan_structured_output(_llm({"structured_output": True}), "openai", _MIXED_ENUM_SCHEMA, binds_tools=False)
    assert plan.mode == "tool"
    assert plan.validation_schema is _MIXED_ENUM_SCHEMA


def test_loud_error_when_mixed_enum_and_forced_choice_refused() -> None:
    # Not carried by the generic native grammar and the model refuses forced tool choice: refused
    # loudly before any request, naming the provider and the construct neither tier can carry.
    with pytest.raises(StructuredOutputUnsupportedError) as excinfo:
        plan_structured_output(
            _llm({"structured_output": True, "tool_choice": False}), "openai", _MIXED_ENUM_SCHEMA, binds_tools=False
        )
    message = str(excinfo.value)
    assert "openai" in message
    assert "enum" in message.lower()
    assert excinfo.value.provider == "openai"


def test_native_minimally_adapts_without_wrapping_an_enum() -> None:
    # A schema representable by the generic native grammar (nullable type-array + single-type
    # type-less enum) stays native for openai/xai/google: the type-array becomes an anyOf, the
    # single-type enum gets its type, and NO enum is wrapped in an anyOf — value sets are preserved.
    schema = {
        "title": "R",
        "type": "object",
        "properties": {
            "status": {"enum": ["open", "closed"]},
            "n": {"type": ["integer", "null"]},
        },
        "required": ["status"],
    }
    plan = plan_structured_output(_llm({"structured_output": True}), "openai", schema, binds_tools=False)
    assert plan.mode == "native"
    assert plan.provider_schema is not None
    status = plan.provider_schema["properties"]["status"]
    assert status.get("type") == "string"
    assert status["enum"] == ["open", "closed"]
    assert "anyOf" not in status
    assert "anyOf" in plan.provider_schema["properties"]["n"]


def test_anthropic_native_carries_the_authored_schema_verbatim() -> None:
    # The splitter shape (a type-less enum with a null member, beside a nullable type-array, over
    # closed objects) is within anthropic's documented contract and is bound directly: the plan is
    # native and provider_schema is a by-value copy of the AUTHORED schema, byte-identical and NOT
    # rewritten (a distinct object, so content equality — not identity).
    plan = plan_structured_output(_llm({"structured_output": True}), "anthropic", _MIXED_ENUM_SCHEMA, binds_tools=False)
    assert plan.mode == "native"
    assert plan.provider_schema == _MIXED_ENUM_SCHEMA
    assert plan.provider_schema is not _MIXED_ENUM_SCHEMA
    assert plan.validation_schema is _MIXED_ENUM_SCHEMA


# Each construct is outside anthropic's documented structured-output contract; the schema is otherwise
# representable (every object closes itself with additionalProperties:false, except where an open
# object IS the construct under test), so the named reason (with a JSON path) is exactly this construct.
_ANTHROPIC_UNSUPPORTED_CONSTRUCTS: dict[str, tuple[dict[str, Any], str]] = {
    "allOf with ref": (
        {
            "title": "AllRef",
            "type": "object",
            "properties": {"x": {"allOf": [{"type": "string"}], "$ref": "#/$defs/A"}},
            "$defs": {"A": {"type": "object", "additionalProperties": False}},
            "required": ["x"],
            "additionalProperties": False,
        },
        "allOf combined with $ref at $.properties.x",
    ),
    "complex enum member": (
        {
            "title": "Cplx",
            "type": "object",
            "properties": {"x": {"enum": ["a", {"k": 1}]}},
            "required": ["x"],
            "additionalProperties": False,
        },
        "a complex type as an enum member at $.properties.x",
    ),
    "numeric constraint": (
        {
            "title": "Num",
            "type": "object",
            "properties": {"n": {"type": "integer", "minimum": 0}},
            "required": ["n"],
            "additionalProperties": False,
        },
        "a numeric constraint at $.properties.n",
    ),
    "string constraint": (
        {
            "title": "Str",
            "type": "object",
            "properties": {"s": {"type": "string", "pattern": "^a(?=b)"}},
            "required": ["s"],
            "additionalProperties": False,
        },
        "a string pattern with a backreference, a lookaround or a word boundary at $.properties.s",
    ),
    "array constraint": (
        {
            "title": "Arr",
            "type": "object",
            "properties": {"a": {"type": "array", "items": {"type": "string"}, "maxItems": 3}},
            "required": ["a"],
            "additionalProperties": False,
        },
        "an array constraint at $.properties.a",
    ),
    "open additionalProperties (true)": (
        {
            "title": "Open",
            "type": "object",
            "properties": {"x": {"type": "string"}},
            "additionalProperties": True,
            "required": ["x"],
        },
        "an object with additionalProperties not false at $",
    ),
    "open additionalProperties (omitted)": (
        {"title": "Omit", "type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]},
        "an object with additionalProperties not false at $",
    ),
}

# The subset the tool tier can bind from a raw dict (the TypedDict converter carries these); an
# allOf+$ref and a complex enum member have no dict TypedDict form, so their tool-tier binding is
# exercised only through the loud-refusal path, which never builds one.
_ANTHROPIC_TOOL_BINDABLE = (
    "numeric constraint",
    "string constraint",
    "array constraint",
    "open additionalProperties (true)",
    "open additionalProperties (omitted)",
)


@pytest.mark.parametrize(
    ("schema", "reason"),
    list(_ANTHROPIC_UNSUPPORTED_CONSTRUCTS.values()),
    ids=list(_ANTHROPIC_UNSUPPORTED_CONSTRUCTS),
)
def test_anthropic_unsupported_construct_names_its_reason_when_refused(schema: dict[str, Any], reason: str) -> None:
    # Native declared but the construct is outside anthropic's contract, and forced tool choice is
    # refused: refused loudly, naming the provider and the exact construct with its JSON path.
    with pytest.raises(StructuredOutputUnsupportedError) as excinfo:
        plan_structured_output(
            _llm({"structured_output": True, "tool_choice": False}), "anthropic", schema, binds_tools=False
        )
    assert reason in str(excinfo.value)
    assert excinfo.value.provider == "anthropic"


_PLANNED_TIERS = [
    ("openai", {}),
    ("anthropic", {"structured_output": True}),
    ("anthropic", {"structured_output": True, "tool_choice": False}),
]
_PLANNED_TIER_IDS = ["tool-capable", "native with tool choice", "native, tool choice refused"]
_TIERS = [*_PLANNED_TIERS, ("openai", {"structured_output": False, "tool_choice": False})]
_TIER_IDS = [*_PLANNED_TIER_IDS, "neither tier"]


def _nested(**properties: Any) -> dict[str, Any]:
    return {
        "title": "Nested",
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


_RULES = "response_format: JSON schema breaks the JSON Schema rules"
_PROPERTY_X = "response_format: JSON schema property 'x' breaks the JSON Schema rules"
_OUTSIDE = (
    "does not resolve: it names a schema outside this one, and no schema is fetched — inline it or move it under $defs"
)
_RULE_BREAKS = [
    (
        {"$ref": "#/$defs/Missing", "$defs": {}},
        f"{_RULES} at $ref: $ref '#/$defs/Missing' does not resolve: nothing at '/$defs/Missing'",
    ),
    (
        _nested(x={"$ref": "#/$defs/Missing"}) | {"$defs": {}},
        f"{_PROPERTY_X}: $ref '#/$defs/Missing' does not resolve: nothing at '/$defs/Missing'",
    ),
    ({"$ref": "https://example.test/s"}, f"{_RULES} at $ref: $ref 'https://example.test/s' {_OUTSIDE}"),
    (_nested(x={"$ref": "https://example.test/s"}), f"{_PROPERTY_X}: $ref 'https://example.test/s' {_OUTSIDE}"),
    (
        _nested(x={"$ref": "#/additionalProperties/x"}),
        f"{_PROPERTY_X}: $ref '#/additionalProperties/x' does not resolve: nothing at '/additionalProperties/x'",
    ),
    (_nested(x={"$ref": 5}), f"{_PROPERTY_X}: 5 is not of type 'string'"),
    (_nested() | {"type": "strng"}, f"{_RULES} at type: 'strng' is not valid under any of the given schemas"),
]
_RULE_BREAK_IDS = [
    "missing at the root",
    "missing nested",
    "external at the root",
    "external nested",
    "through a scalar",
    "a ref that is no string",
    "a malformed dict with no ref",
]


@pytest.mark.parametrize(("provider", "profile"), _TIERS, ids=_TIER_IDS)
@pytest.mark.parametrize(("schema", "message"), _RULE_BREAKS, ids=_RULE_BREAK_IDS)
def test_a_dict_that_breaks_the_json_schema_rules_is_the_checks_refusal_on_every_tier(
    provider: str, profile: dict[str, Any], schema: dict[str, Any], message: str
) -> None:
    with pytest.raises(InvalidResponseFormatError) as raised:
        plan_structured_output(_llm(profile), provider, schema, binds_tools=False)

    assert raised.value.args == (message,)


_UNINLINABLE = (
    "response_format: its $refs cannot be inlined: write each as a path of plain names from the root, "
    "such as #/$defs/Item, use $ref as no property's name and no key of a value, and keep their chain short"
)
_DEEP_CHAIN = _nested(x={"$ref": "#/$defs/d0"}) | {
    "$defs": {**{f"d{index}": {"$ref": f"#/$defs/d{index + 1}"} for index in range(1000)}, "d1000": {"type": "string"}}
}
_UNINLINABLE_REFS = [
    _nested(x={"$ref": "#A"}) | {"$defs": {"a": {"$anchor": "A", "type": "string"}}},
    _nested(**{"$ref": {"type": "string"}}),
    _DEEP_CHAIN,
]
_UNINLINABLE_IDS = ["to an anchor", "a property named $ref", "a chain too deep"]


@pytest.mark.parametrize(("provider", "profile"), _TIERS, ids=_TIER_IDS)
@pytest.mark.parametrize("schema", _UNINLINABLE_REFS, ids=_UNINLINABLE_IDS)
def test_refs_the_resolver_cannot_inline_are_the_kits_one_refusal_on_every_tier(
    provider: str, profile: dict[str, Any], schema: dict[str, Any]
) -> None:
    with pytest.raises(InvalidResponseFormatError) as raised:
        plan_structured_output(_llm(profile), provider, schema, binds_tools=False)

    assert raised.value.args == (_UNINLINABLE,)


@pytest.mark.parametrize(("provider", "profile"), _PLANNED_TIERS, ids=_PLANNED_TIER_IDS)
def test_a_dict_schema_is_resolved_once_per_plan(
    monkeypatch: pytest.MonkeyPatch, provider: str, profile: dict[str, Any]
) -> None:
    calls: list[dict[str, Any]] = []

    def counting(schema: dict[str, Any]) -> dict[str, Any]:
        calls.append(schema)
        return dereference_refs(schema)

    monkeypatch.setattr(structured, "dereference_refs", counting)
    schema = {
        "title": "Once",
        "type": "object",
        "properties": {"x": {"$ref": "#/$defs/X"}},
        "required": ["x"],
        "additionalProperties": False,
        "$defs": {"X": {"type": "string"}},
    }

    plan_structured_output(_llm(profile), provider, schema, binds_tools=False)

    assert calls == [schema]


@pytest.mark.parametrize("key", _ANTHROPIC_TOOL_BINDABLE)
def test_anthropic_unsupported_construct_routes_to_tool_when_capable(key: str) -> None:
    # The same construct, with forced tool choice allowed: not natively representable for anthropic,
    # so it falls to the tool tier with the authored schema.
    schema, _ = _ANTHROPIC_UNSUPPORTED_CONSTRUCTS[key]
    plan = plan_structured_output(_llm({"structured_output": True}), "anthropic", schema, binds_tools=False)
    assert plan.mode == "tool"
    assert plan.validation_schema is schema


class _RecNode(BaseModel):
    """A self-referential model: its JSON schema is a ``$ref`` cycle anthropic cannot carry."""

    value: int
    child: _RecNode | None = None


def test_anthropic_recursive_schema_named_reason_and_tool_tier() -> None:
    # A recursive schema ($ref cycle): refused loudly naming it when forced choice is refused, and
    # carried by the tool tier (a pydantic model expressing the cycle through forward references)
    # when forced choice is allowed.
    with pytest.raises(StructuredOutputUnsupportedError) as excinfo:
        plan_structured_output(
            _llm({"structured_output": True, "tool_choice": False}), "anthropic", _RecNode, binds_tools=False
        )
    assert "recursive schema" in str(excinfo.value)
    plan = plan_structured_output(_llm({"structured_output": True}), "anthropic", _RecNode, binds_tools=False)
    assert plan.mode == "tool"
    # A pydantic-authored schema binds its own class, whatever its JSON schema holds.
    assert plan.tool_schema is _RecNode


def test_a_recursive_dict_schema_stays_tool_tier_dereferenced() -> None:
    schema = {
        "title": "Tree",
        "type": "object",
        "properties": {"node": {"$ref": "#/$defs/Node"}},
        "$defs": {"Node": {"type": "object", "properties": {"next": {"$ref": "#/$defs/Node"}}}},
    }
    plan = plan_structured_output(_llm({}), "anthropic", schema, binds_tools=False)
    assert plan.mode == "tool"
    assert isinstance(plan.tool_schema, dict)
    assert "$ref" not in plan.tool_schema["properties"]["node"]


def test_a_recursive_dict_schema_with_a_root_ref_stays_tool_tier() -> None:
    # The shape a self-referencing pydantic model's ``model_json_schema()`` emits: the root is a
    # ``$ref`` into ``$defs``, so the object keys only appear once the root is resolved.
    schema = _RecNode.model_json_schema()
    assert "$ref" in schema
    assert "type" not in schema
    plan = plan_structured_output(_llm({}), "anthropic", schema, binds_tools=False)
    assert plan.mode == "tool"
    assert plan.validation_schema is schema
    assert isinstance(plan.tool_schema, dict)
    assert plan.tool_schema["type"] == "object"
    assert set(plan.tool_schema["properties"]) == {"value", "child"}
    assert "$ref" not in plan.tool_schema


def test_a_root_ref_to_an_any_of_fans_out_like_an_authored_any_of() -> None:
    schema = {
        "title": "Either",
        "$ref": "#/$defs/Choice",
        "$defs": {
            "Choice": {
                "anyOf": [
                    {"type": "object", "properties": {"a": {"type": "string"}}},
                    {"type": "object", "properties": {"b": {"type": "integer"}}},
                ]
            }
        },
    }
    plan = plan_structured_output(_llm({}), "anthropic", schema, binds_tools=False)
    assert plan.mode == "tool"
    assert isinstance(plan.tool_schema, dict)
    assert [variant["title"] for variant in plan.tool_schema["oneOf"]] == ["Either_any0", "Either_any1"]


def test_a_root_ref_to_an_array_is_refused_naming_the_array() -> None:
    schema = {
        "title": "Rows",
        "$ref": "#/$defs/Rows",
        "$defs": {"Rows": {"type": "array", "items": {"type": "string"}}},
    }
    with pytest.raises(InvalidResponseFormatError, match=r"got a top-level array$"):
        plan_structured_output(_llm({}), "anthropic", schema, binds_tools=False)


_SIXTEEN_UNION = {
    "title": "Big",
    "type": "object",
    "properties": {f"p{i}": {"type": ["string", "null"]} for i in range(16)},
    "additionalProperties": False,
}
_SEVENTEEN_UNION = {
    "title": "Big",
    "type": "object",
    "properties": {
        **{f"p{i}": {"type": ["string", "null"]} for i in range(16)},
        "nested": {
            "type": "object",
            "properties": {"inner": {"type": ["integer", "null"]}},
            "additionalProperties": False,
        },
    },
    "additionalProperties": False,
}
_TWENTYFOUR_OPTIONAL = {
    "title": "Big",
    "type": "object",
    "properties": {f"p{i}": {"type": "string"} for i in range(24)},
    "additionalProperties": False,
}
_TWENTYFIVE_OPTIONAL = {
    "title": "Big",
    "type": "object",
    "properties": {f"p{i}": {"type": "string"} for i in range(25)},
    "additionalProperties": False,
}


def test_anthropic_union_count_at_the_limit_is_representable() -> None:
    # Exactly 16 parameters using a type array: within the documented counted limit, so native and
    # carried verbatim (a by-value copy — content equality).
    plan = plan_structured_output(_llm({"structured_output": True}), "anthropic", _SIXTEEN_UNION, binds_tools=False)
    assert plan.mode == "native"
    assert plan.provider_schema == _SIXTEEN_UNION
    assert plan.provider_schema is not _SIXTEEN_UNION


def test_anthropic_union_count_over_the_limit_names_its_reason() -> None:
    # 17 parameters using anyOf or type arrays, counting a nested one: over the documented limit.
    with pytest.raises(StructuredOutputUnsupportedError) as excinfo:
        plan_structured_output(
            _llm({"structured_output": True, "tool_choice": False}), "anthropic", _SEVENTEEN_UNION, binds_tools=False
        )
    assert "more than 16 parameters using anyOf or type arrays" in str(excinfo.value)


def test_anthropic_optional_count_at_the_limit_is_representable() -> None:
    # Exactly 24 optional parameters: within the documented counted limit, so native (a by-value
    # copy — content equality).
    plan = plan_structured_output(
        _llm({"structured_output": True}), "anthropic", _TWENTYFOUR_OPTIONAL, binds_tools=False
    )
    assert plan.mode == "native"
    assert plan.provider_schema == _TWENTYFOUR_OPTIONAL
    assert plan.provider_schema is not _TWENTYFOUR_OPTIONAL


def test_anthropic_optional_count_over_the_limit_names_its_reason() -> None:
    # 25 optional parameters: over the documented limit.
    with pytest.raises(StructuredOutputUnsupportedError) as excinfo:
        plan_structured_output(
            _llm({"structured_output": True, "tool_choice": False}),
            "anthropic",
            _TWENTYFIVE_OPTIONAL,
            binds_tools=False,
        )
    assert "more than 24 optional parameters" in str(excinfo.value)


def test_native_when_declared_bindable_and_representable() -> None:
    plan = plan_structured_output(_llm({"structured_output": True}), "openai", _SCHEMA, binds_tools=False)
    assert plan.mode == "native"
    assert plan.name == "Answer"
    assert plan.provider == "openai"
    assert plan.provider_schema is not None
    # The portable form drives the native bind; the original dict stays the validation schema.
    assert plan.validation_schema is _SCHEMA
    assert not isinstance(plan.provider_schema["properties"]["value"].get("type"), list)


def test_tool_when_native_not_declared_and_forced_choice_allowed() -> None:
    plan = plan_structured_output(_llm({}), "openai", _SCHEMA, binds_tools=False)
    assert plan.mode == "tool"
    assert plan.tool_schema == _SCHEMA


_AUTHORED = {
    "title": "Authored",
    "description": "what the model fills",
    "type": "object",
    "properties": {
        "count": {"type": "integer", "description": "how many"},
        "when": {"type": "string", "format": "date-time"},
        "label": {"type": "string", "default": "none"},
        "kind": {"$ref": "#/$defs/Kind"},
    },
    "required": ["count"],
    "$defs": {"Kind": {"type": "string", "enum": ["a", "b"], "description": "the kind"}},
}


def test_tool_schema_is_the_dereferenced_authored_dict() -> None:
    plan = plan_structured_output(_llm({}), "openai", _AUTHORED, binds_tools=False)
    assert plan.mode == "tool"
    schema = plan.tool_schema
    assert isinstance(schema, dict)
    assert schema["description"] == "what the model fills"
    assert schema["properties"]["count"] == {"type": "integer", "description": "how many"}
    assert schema["properties"]["when"]["format"] == "date-time"
    assert schema["properties"]["label"]["default"] == "none"
    assert schema["properties"]["kind"] == {"type": "string", "enum": ["a", "b"], "description": "the kind"}
    # The authored dict is never mutated and no int64 bound the author never wrote is added.
    assert "$ref" in _AUTHORED["properties"]["kind"]
    assert "minimum" not in schema["properties"]["count"]
    assert "maximum" not in schema["properties"]["count"]


class _Authored(BaseModel):
    """A pydantic-authored response format."""

    value: int


def test_tool_schema_is_the_authored_pydantic_class() -> None:
    plan = plan_structured_output(_llm({}), "openai", _Authored, binds_tools=False)
    assert plan.tool_schema is _Authored


def test_a_top_level_oneof_of_titled_objects_binds_as_authored() -> None:
    schema = {
        "title": "Either",
        "oneOf": [
            {"title": "Left", "type": "object", "properties": {"l": {"type": "string"}}},
            {"title": "Right", "type": "object", "properties": {"r": {"type": "integer"}}},
        ],
    }
    plan = plan_structured_output(_llm({}), "openai", schema, binds_tools=False)
    assert plan.tool_schema == schema


def test_a_top_level_anyof_is_presented_as_a_oneof_fan_out_with_variant_names() -> None:
    schema = {
        "title": "Either",
        "anyOf": [
            {"title": "Left", "type": "object", "properties": {"l": {"type": "string"}}},
            {"type": "object", "properties": {"r": {"type": "integer"}}},
        ],
    }
    plan = plan_structured_output(_llm({}), "openai", schema, binds_tools=False)
    assert plan.tool_schema == {
        "title": "Either",
        "oneOf": [
            {"title": "Left", "type": "object", "properties": {"l": {"type": "string"}}},
            {"title": "Either_any1", "type": "object", "properties": {"r": {"type": "integer"}}},
        ],
    }
    # Validation stays against the authored anyOf.
    assert plan.validation_schema is schema


@pytest.mark.parametrize(
    ("schema", "kind"),
    [
        ({"title": "List", "type": "array", "items": {"type": "string"}}, "array"),
        ({"title": "Scalar", "type": "string"}, "string"),
        ({"title": "Choice", "enum": ["x", "y"]}, "schema without a type"),
    ],
)
def test_a_non_object_top_level_is_refused_at_plan_time(schema: dict[str, Any], kind: str) -> None:
    with pytest.raises(InvalidResponseFormatError) as raised:
        plan_structured_output(_llm({}), "openai", schema, binds_tools=False)

    assert raised.value.args == (
        f"response_format {schema['title']!r}: the tool tier binds an object schema or a oneOf/anyOf of object "
        f"schemas; got a top-level {kind}",
    )


_OBJECT_A = {"title": "A", "type": "object", "properties": {"a": {"type": "string"}}}
_OBJECT_B = {"title": "B", "type": "object", "properties": {"b": {"type": "integer"}}}
_NON_OBJECT_VARIANTS = [
    ({"title": "Loose", "anyOf": [_OBJECT_A, True]}, "anyOf whose variant 1 is true"),
    ({"title": "Loose", "anyOf": [False, _OBJECT_A]}, "anyOf whose variant 0 is false"),
    ({"title": "Loose", "anyOf": [{"type": "string"}, _OBJECT_A]}, "anyOf whose variant 0 is of type string"),
    ({"title": "Loose", "anyOf": [_OBJECT_A, {"type": "integer"}]}, "anyOf whose variant 1 is of type integer"),
    (
        {"title": "Loose", "oneOf": [{"title": "S", "type": "string"}, _OBJECT_A]},
        "oneOf whose variant 0 is of type string",
    ),
    (
        {"title": "Loose", "oneOf": [_OBJECT_A, {"title": "I", "type": "integer"}]},
        "oneOf whose variant 1 is of type integer",
    ),
    (
        {"title": "Loose", "oneOf": [_OBJECT_A, {"oneOf": [_OBJECT_B, {"title": "E", "enum": ["x"]}]}]},
        "oneOf whose variant 2 is a schema without a type",
    ),
]
_NON_OBJECT_VARIANT_IDS = [
    "anyOf true",
    "anyOf false",
    "anyOf string",
    "anyOf integer",
    "oneOf string",
    "oneOf integer",
    "nested oneOf enum",
]


@pytest.mark.parametrize(("schema", "kind"), _NON_OBJECT_VARIANTS, ids=_NON_OBJECT_VARIANT_IDS)
def test_a_union_with_a_variant_that_is_no_object_schema_is_refused_on_the_tool_tier(
    schema: dict[str, Any], kind: str
) -> None:
    with pytest.raises(InvalidResponseFormatError) as raised:
        plan_structured_output(_llm({}), "openai", schema, binds_tools=False)

    assert raised.value.args == (
        "response_format 'Loose': the tool tier binds an object schema or a oneOf/anyOf of object schemas; "
        f"got a top-level {kind}",
    )


_NATIVE_TIERS = _PLANNED_TIERS[1:]
_NATIVE_TIER_IDS = _PLANNED_TIER_IDS[1:]


@pytest.mark.parametrize(("provider", "profile"), _NATIVE_TIERS, ids=_NATIVE_TIER_IDS)
def test_an_anyof_with_a_non_object_variant_stays_on_the_provider_tier(provider: str, profile: dict[str, Any]) -> None:
    schema = {"title": "Scalar", "anyOf": [{"type": "string"}, {"type": "integer"}]}
    assert plan_structured_output(_llm(profile), provider, schema, binds_tools=False).mode == "native"


def _closed(**schema: Any) -> dict[str, Any]:
    return {**schema, "type": "object", "additionalProperties": False}


_PICK = _closed(title="Pick", properties={"x": {"type": "string"}, "y": {"type": "string"}})
_OBJECTS_CARRYING_A_ONE_OF = [
    {**_PICK, "oneOf": [{"required": ["x"]}, {"required": ["y"]}]},
    {**_PICK, "oneOf": [_closed(**_OBJECT_A), _closed(**_OBJECT_B)]},
]
_OBJECTS_CARRYING_A_ONE_OF_IDS = ["exclusive fields", "oneOf of objects"]


@pytest.mark.parametrize("schema", _OBJECTS_CARRYING_A_ONE_OF, ids=_OBJECTS_CARRYING_A_ONE_OF_IDS)
def test_an_object_schema_carrying_a_one_of_is_refused_on_the_tool_tier(schema: dict[str, Any]) -> None:
    with pytest.raises(InvalidResponseFormatError) as raised:
        plan_structured_output(_llm({}), "openai", schema, binds_tools=False)

    assert raised.value.args == (
        "response_format 'Pick': the tool tier binds an object schema or a oneOf/anyOf of object schemas; "
        "got a top-level object schema carrying a oneOf",
    )


@pytest.mark.parametrize("schema", _OBJECTS_CARRYING_A_ONE_OF, ids=_OBJECTS_CARRYING_A_ONE_OF_IDS)
def test_an_object_schema_carrying_a_one_of_that_no_tier_takes_is_refused_naming_it(schema: dict[str, Any]) -> None:
    with pytest.raises(StructuredOutputUnsupportedError, match=r"not natively representable: a oneOf at \$;"):
        plan_structured_output(
            _llm({"structured_output": True, "tool_choice": False}), "anthropic", schema, binds_tools=False
        )


@pytest.mark.parametrize("provider", ["anthropic", "openai", "xai"])
def test_a_one_of_of_objects_takes_the_tool_tier_on_a_native_model(provider: str) -> None:
    schema = {"title": "Either", "oneOf": [_closed(**_OBJECT_A), _closed(**_OBJECT_B)]}

    plan = plan_structured_output(_llm({"structured_output": True}), provider, schema, binds_tools=False)

    assert (plan.mode, plan.tool_schema) == ("tool", schema)


def test_a_one_of_leaf_that_is_an_object_schema_carrying_a_one_of_is_refused_on_the_tool_tier() -> None:
    carrier = {"title": "W", "type": "object", "properties": {"w": {"type": "string"}}, "oneOf": [_OBJECT_B]}
    schema = {"title": "Loose", "oneOf": [_OBJECT_A, carrier]}

    with pytest.raises(InvalidResponseFormatError) as raised:
        plan_structured_output(_llm({}), "openai", schema, binds_tools=False)

    assert raised.value.args == (
        "response_format 'Loose': the tool tier binds an object schema or a oneOf/anyOf of object schemas; "
        "got a top-level oneOf whose variant 1 is an object schema carrying a oneOf",
    )


def test_an_anyof_variant_holding_a_one_of_fans_out_its_leaves_named_by_their_place() -> None:
    untitled_a = {"type": "object", "properties": {"a": {"type": "string"}}}
    untitled_b = {"type": "object", "properties": {"b": {"type": "integer"}}}
    schema = {"title": "P", "anyOf": [{"oneOf": [untitled_a, untitled_b]}, _OBJECT_A]}

    plan = plan_structured_output(_llm({}), "openai", schema, binds_tools=False)

    assert plan.tool_schema == {
        "title": "P",
        "oneOf": [{**untitled_a, "title": "P_any0"}, {**untitled_b, "title": "P_any1"}, _OBJECT_A],
    }
    assert plan.validation_schema is schema


def test_an_anyof_leaf_with_a_blank_title_is_named_by_its_place() -> None:
    blank = {"title": "   ", "type": "object", "properties": {"a": {"type": "string"}}}
    schema = {"title": "P", "anyOf": [blank, _OBJECT_B]}

    plan = plan_structured_output(_llm({}), "openai", schema, binds_tools=False)

    assert plan.tool_schema == {"title": "P", "oneOf": [{**blank, "title": "P_any0"}, _OBJECT_B]}


def test_an_object_schema_carrying_an_anyof_binds_as_authored() -> None:
    schema = {"title": "P", "type": "object", "properties": {"a": {"type": "string"}}, "anyOf": [{"required": ["a"]}]}

    plan = plan_structured_output(_llm({}), "openai", schema, binds_tools=False)

    assert (plan.mode, plan.tool_schema) == ("tool", schema)


# --- the name a provider is sent ------------------------------------------------------------------

_REPORT = _closed(title="Weather Report", properties={"a": {"type": "string"}})


def _sent_tools(plan: StructuredOutputPlan) -> list[str]:
    return StructuredOutputRailMiddleware(plan, retries=0).tool_names


@pytest.mark.parametrize(
    ("title", "sent"),
    [
        ("Weather Report", "Weather_Report"),
        ("Météo/été", "M_t_o__t_"),
        ("a-b_C9", "a-b_C9"),
        ("x" * 70, "x" * 64),
    ],
    ids=["a space", "other letters", "none changed", "too long"],
)
@pytest.mark.parametrize("provider", ["openai", "xai"])
def test_the_name_sent_is_the_title_as_a_provider_takes_one_in_both_forms(provider: str, title: str, sent: str) -> None:
    schema = {**_REPORT, "title": title}
    native = plan_structured_output(_llm({"structured_output": True}), provider, schema, binds_tools=False)
    tool = plan_structured_output(_llm({}), provider, schema, binds_tools=False)

    assert (native.mode, tool.mode) == ("native", "tool")
    assert native.provider_schema is not None
    bound = native_structured_output_kwargs(provider, native.name, native.provider_schema)
    named = bound["response_format"]["json_schema"]
    assert (named["name"], named["schema"]["title"]) == (sent, sent)
    assert convert_to_openai_tool(named["schema"])["function"]["name"] == sent
    assert _sent_tools(tool) == [sent]
    assert (native.validation_schema, tool.validation_schema) == (schema, schema)


@pytest.mark.parametrize("union", ["oneOf", "anyOf"])
def test_two_titles_that_give_one_name_give_two_tools(union: str) -> None:
    variants = [{**_REPORT, "title": title} for title in ("Weather Report", "Weather_Report", "Weather.Report")]

    plan = plan_structured_output(_llm({}), "openai", {"title": "Either", union: variants}, binds_tools=False)

    assert _sent_tools(plan) == ["Weather_Report_0", "Weather_Report", "Weather_Report_2"]


def test_two_long_titles_that_give_one_name_stay_within_the_bound() -> None:
    variants = [{**_REPORT, "title": "x" * 64 + tail} for tail in ("a", "b")]

    plan = plan_structured_output(_llm({}), "openai", {"title": "Either", "oneOf": variants}, binds_tools=False)

    assert _sent_tools(plan) == ["x" * 64, "x" * 62 + "_1"]


@pytest.mark.parametrize(
    ("titles", "sent"),
    [
        (["a_b", "a b", "a_b_1"], ["a_b", "a_b_2", "a_b_1"]),
        (["x" * 62 + "_1", "x" * 62 + "_1y"], ["x" * 62 + "_1", "x" * 62 + "_2"]),
    ],
    ids=["another variant's title", "a cut name that ends as its place"],
)
def test_a_name_made_for_a_variant_is_no_other_variants(titles: list[str], sent: list[str]) -> None:
    variants = [{**_REPORT, "title": title} for title in titles]

    plan = plan_structured_output(_llm({}), "openai", {"title": "U", "oneOf": variants}, binds_tools=False)

    assert _sent_tools(plan) == sent


def test_an_untitled_variant_of_a_title_with_a_space_is_named_by_its_place() -> None:
    untitled = {"type": "object", "properties": {"a": {"type": "string"}}}

    plan = plan_structured_output(
        _llm({}), "openai", {"title": "Weather Report", "anyOf": [untitled, untitled]}, binds_tools=False
    )

    assert _sent_tools(plan) == ["Weather_Report_any0", "Weather_Report_any1"]


class _Page[T](BaseModel):
    """A page of items."""

    items: list[T]


def test_a_class_whose_name_no_provider_takes_is_sent_under_one_it_does() -> None:
    plan = plan_structured_output(_llm({}), "openai", _Page[int], binds_tools=False)

    assert _sent_tools(plan) == ["_Page_int_"]
    assert plan.validation_schema is _Page[int]
    bound = plan.tool_schema
    assert isinstance(bound, type)
    assert _Page[int] in bound.__mro__
    assert bound.__doc__ == _Page[int].__doc__


_OBJECT_HOLDING_A_NON_OBJECT = {
    "title": "Holder",
    "type": "object",
    "properties": {"value": {"anyOf": [{"type": "string"}, {"type": "integer"}]}},
}


@pytest.mark.parametrize("union", ["anyOf", "oneOf"])
def test_a_union_of_objects_binds_whatever_its_variants_nest(union: str) -> None:
    schema = {"title": "Either", union: [_OBJECT_A, _OBJECT_HOLDING_A_NON_OBJECT]}

    plan = plan_structured_output(_llm({}), "openai", schema, binds_tools=False)

    assert plan.mode == "tool"
    assert plan.tool_schema == {"title": "Either", "oneOf": [_OBJECT_A, _OBJECT_HOLDING_A_NON_OBJECT]}


_OPTIONAL_SCHEMA = {"title": "Opt", "type": "object", "properties": {"s": {"type": "string"}}}
_NESTED_OPTIONAL_SCHEMA = {
    "title": "Nested",
    "type": "object",
    "properties": {"items": {"type": "array", "items": {"type": "object", "properties": {"x": {"type": "integer"}}}}},
}


@pytest.mark.parametrize("schema", [_OPTIONAL_SCHEMA, _NESTED_OPTIONAL_SCHEMA])
def test_tool_tier_binds_a_dict_convertible_to_an_openai_tool(schema: dict[str, Any]) -> None:
    # A schema whose properties are all optional (no ``required``) converts and binds cleanly.
    plan = plan_structured_output(_llm({}), "openai", schema, binds_tools=False)
    assert plan.mode == "tool"
    assert plan.tool_schema == schema
    convert_to_openai_tool(schema)


def test_tool_when_provider_has_no_native_binding() -> None:
    # The model declares native output, but the kit has no binding for the provider.
    plan = plan_structured_output(_llm({"structured_output": True}), "mistral", _SCHEMA, binds_tools=False)
    assert plan.mode == "tool"


def test_tool_when_schema_not_natively_representable() -> None:
    # Native declared and bindable, but a map object is not representable natively.
    plan = plan_structured_output(_llm({"structured_output": True}), "openai", _MAP_SCHEMA, binds_tools=False)
    assert plan.mode == "tool"


def test_refused_when_neither_capability() -> None:
    with pytest.raises(StructuredOutputUnsupportedError) as excinfo:
        plan_structured_output(
            _llm({"structured_output": False, "tool_choice": False}), "openai", _SCHEMA, binds_tools=False
        )
    message = str(excinfo.value)
    assert "fake-model" in message
    assert "openai" in message
    assert "native structured output" in message
    assert "forced tool choice" in message
    assert excinfo.value.provider == "openai"
    assert len(excinfo.value.reasons) == 2


def test_plan_is_frozen() -> None:
    plan = plan_structured_output(_llm({"structured_output": True}), "openai", _SCHEMA, binds_tools=False)
    assert isinstance(plan, StructuredOutputPlan)
    with pytest.raises(FrozenInstanceError):
        plan.mode = "tool"  # pyright: ignore[reportAttributeAccessIssue] - the assignment a frozen plan refuses


def test_native_kwargs_per_provider() -> None:
    # anthropic binds the schema DIRECTLY and VERBATIM through output_config (no response_format,
    # no name wrapper); the schema object is carried unchanged.
    anthropic_kwargs = native_structured_output_kwargs("anthropic", "Answer", _SCHEMA)
    assert anthropic_kwargs == {"output_config": {"format": {"type": "json_schema", "schema": _SCHEMA}}}
    assert anthropic_kwargs["output_config"]["format"]["schema"] is _SCHEMA

    # openai/xai keep the OpenAI-shaped response_format with the named json_schema.
    openai_kwargs = native_structured_output_kwargs("openai", "Answer", _SCHEMA)
    assert openai_kwargs == {
        "response_format": {"type": "json_schema", "json_schema": {"name": "Answer", "schema": _SCHEMA}}
    }
    assert native_structured_output_kwargs("xai", "Answer", _SCHEMA) == openai_kwargs

    # google keeps its own response_json_schema.
    google_kwargs = native_structured_output_kwargs("google", "Answer", _SCHEMA)
    assert google_kwargs == {"response_mime_type": "application/json", "response_json_schema": _SCHEMA}


def test_supports_native_per_provider() -> None:
    assert supports_native_structured_output("openai") is True
    assert supports_native_structured_output("anthropic") is True
    assert supports_native_structured_output("xai") is True
    assert supports_native_structured_output("google") is True
    assert supports_native_structured_output("mistral") is False
    assert supports_native_structured_output("ollama") is False
    assert supports_native_structured_output("huggingface") is False


def test_unknown_provider_raises() -> None:
    with pytest.raises(ValueError, match="Unsupported chat model provider"):
        supports_native_structured_output("nope")
    with pytest.raises(ValueError, match="no native structured-output binding"):
        native_structured_output_kwargs("mistral", "Answer", _SCHEMA)


def _chat_model(provider: str, **kwargs: Any) -> BaseChatModel:
    """``provider``'s own chat model, declaring native structured output; it is asked nothing."""
    llm = get_llm(provider, model="a-model", api_key="k", **kwargs)
    return llm.model_copy(update={"profile": {"structured_output": True}})


@pytest.mark.parametrize(
    ("provider", "kwargs", "mode"),
    [
        ("openai", {}, "tool"),
        ("xai", {}, "tool"),
        ("openai", {"use_responses_api": True}, "native"),
        ("anthropic", {}, "native"),
        ("google", {}, "native"),
    ],
    ids=["openai", "xai", "openai-responses", "anthropic", "google"],
)
def test_a_run_with_tools_takes_the_tool_tier_only_where_the_native_binding_cannot_stand_beside_them(
    provider: str, kwargs: dict[str, Any], mode: str
) -> None:
    llm = _chat_model(provider, **kwargs)
    schema = {**_SCHEMA, "additionalProperties": False}

    assert plan_structured_output(llm, provider, schema, binds_tools=True).mode == mode
    assert plan_structured_output(llm, provider, schema, binds_tools=False).mode == "native"


@pytest.mark.parametrize(
    ("model", "mode"),
    [
        ("gemini-2.0-flash", "tool"),
        ("gemini-2.5-flash", "tool"),
        ("models/gemini-2.5-pro", "tool"),
        ("gemini-3.8-flash", "native"),
        ("gemini-4-neon", "native"),
        ("gemini-helium", "native"),
    ],
)
def test_a_gemini_run_with_tools_takes_the_native_tier_from_the_third_series_on(model: str, mode: str) -> None:
    llm = get_llm("google", model=model, api_key="k").model_copy(update={"profile": {"structured_output": True}})

    assert plan_structured_output(llm, "google", _SCHEMA, binds_tools=True).mode == mode
    assert plan_structured_output(llm, "google", _SCHEMA, binds_tools=False).mode == "native"


def test_a_run_whose_tools_would_be_strict_is_refused_where_the_model_refuses_forced_choice() -> None:
    llm = _llm({"structured_output": True, "tool_choice": False})

    with pytest.raises(
        StructuredOutputUnsupportedError, match="its native binding would make the call's tools strict; and it"
    ):
        plan_structured_output(llm, "openai", _SCHEMA, binds_tools=True)


def test_a_provider_without_a_native_binding_refuses_no_tools_and_an_unknown_one_is_refused() -> None:
    for provider in ("mistral", "ollama", "huggingface"):
        assert native_beside_tools_refusal(provider, _llm({})) is None
    with pytest.raises(ValueError, match="Unsupported chat model provider"):
        native_beside_tools_refusal("nope", _llm({}))
