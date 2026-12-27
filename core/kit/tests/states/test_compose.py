"""The composition of attached templates into a state's effective schema: placement, reference rebasing, the
root attach's merge, and the refusals of a composed schema that cannot keep its meaning."""

from __future__ import annotations

import dataclasses
import re

import pytest
from jsonschema import Draft202012Validator
from tai42_contract.states.errors import AttachConflictError, SchemaValidationError

from tai42_kit.states import schema_rules
from tai42_kit.states.schema_rules import validate_schema
from tai42_kit.states.templates import StateTemplate, compose_effective_schema, validate_template
from tai42_kit.utils.data.json_schema_util import evaluated_subschemas

_M20 = "https://json-schema.org/draft/2020-12/schema"
_APPLICATOR = "https://json-schema.org/draft/2020-12/meta/applicator"


def _doc(**over):
    doc = {
        "kind": "state-template",
        "name": "demo",
        "schema": {"type": "object", "properties": {"x": {"type": "string"}}},
    }
    doc.update(over)
    return doc


async def test_compose_effective_schema_places_fragment() -> None:
    base = {"type": "object", "properties": {"top": {"type": "string"}}}
    template = validate_template(_doc(name="m", schema={"type": "object", "properties": {"y": {"type": "integer"}}}))
    effective = compose_effective_schema(base, [(template, ["sub"], {})])
    assert effective["properties"]["top"] == {"type": "string"}
    assert effective["properties"]["sub"]["properties"]["y"] == {"type": "integer"}


def test_compose_an_object_base_with_no_property_and_no_attachment() -> None:
    assert compose_effective_schema({"type": "object"}, []) == {"type": "object"}


async def test_compose_a_root_attach_onto_an_object_base_with_no_property() -> None:
    template = validate_template(
        _doc(
            name="m",
            schema={
                "type": "object",
                "properties": {"tag": {"$ref": "#/$defs/t"}, "n": {"type": "integer"}},
                "required": ["tag"],
                "$defs": {"t": {"type": "string"}},
            },
        )
    )
    assert compose_effective_schema({"type": "object"}, [(template, [], {})]) == {
        "type": "object",
        "properties": {"tag": {"$ref": "#/$defs/t"}, "n": {"type": "integer"}},
        "required": ["tag"],
        "$defs": {"t": {"type": "string"}},
    }


async def test_compose_effective_schema_collision_refused() -> None:
    base = {"type": "object", "properties": {"sub": {"type": "string"}}}
    template = validate_template(_doc(name="m"))
    with pytest.raises(AttachConflictError, match="collides"):
        compose_effective_schema(base, [(template, ["sub"], {})])


async def test_compose_effective_schema_overlap_refused() -> None:
    template = validate_template(_doc(name="m"))
    base = {"type": "object", "properties": {}}
    with pytest.raises(AttachConflictError, match="overlaps"):
        compose_effective_schema(base, [(template, ["a"], {}), (template, ["a", "b"], {})])


_BASE = {"type": "object", "properties": {"n": {"type": "integer"}}}
_RECURSIVE_FRAGMENT = {
    "type": "object",
    "properties": {"tag": {"$ref": "#/$defs/t"}, "child": {"$ref": "#"}},
    "$defs": {"t": {"type": "string"}},
}


def _paths(effective: dict, doc: dict) -> list[str]:
    return sorted(error.json_path for error in Draft202012Validator(effective).iter_errors(doc))


async def test_compose_rebases_fragment_pointer_refs_to_the_attach_path() -> None:
    template = validate_template(_doc(name="m", schema=_RECURSIVE_FRAGMENT))
    effective = compose_effective_schema(_BASE, [(template, ["box"], {})])
    box = effective["properties"]["box"]
    assert box["properties"]["tag"] == {"$ref": "#/properties/box/$defs/t"}
    assert box["properties"]["child"] == {"$ref": "#/properties/box"}
    validate_schema(effective)
    assert _paths(effective, {"box": {"tag": 1}}) == ["$.box.tag"]
    assert _paths(effective, {"box": {"child": {"tag": 5}}}) == ["$.box.child.tag"]
    # ``#`` is the fragment's own root, never the state's: a base field name inside the child is free.
    assert _paths(effective, {"box": {"child": {"n": "s"}}}) == []


async def test_compose_rebases_refs_at_a_nested_path() -> None:
    template = validate_template(_doc(name="m", schema=_RECURSIVE_FRAGMENT))
    effective = compose_effective_schema(_BASE, [(template, ["x", "y"], {})])
    tag = effective["properties"]["x"]["properties"]["y"]["properties"]["tag"]
    assert tag == {"$ref": "#/properties/x/properties/y/$defs/t"}
    validate_schema(effective)
    assert _paths(effective, {"x": {"y": {"tag": 1}}}) == ["$.x.y.tag"]


async def test_compose_rebases_refs_escaping_the_path_segment() -> None:
    template = validate_template(_doc(name="m", schema=_RECURSIVE_FRAGMENT))
    effective = compose_effective_schema(_BASE, [(template, ["a/b c"], {})])
    assert effective["properties"]["a/b c"]["properties"]["tag"] == {"$ref": "#/properties/a~1b%20c/$defs/t"}
    validate_schema(effective)
    assert _paths(effective, {"a/b c": {"tag": 1}}) == ["$['a/b c'].tag"]


_ANCHOR_FRAGMENT = {
    "type": "object",
    "properties": {"tag": {"$ref": "#t"}},
    "$defs": {"t": {"$anchor": "t", "type": "string"}},
}


async def test_compose_leaves_anchor_refs_untouched_and_resolvable() -> None:
    template = validate_template(_doc(name="m", schema=_ANCHOR_FRAGMENT))
    effective = compose_effective_schema(_BASE, [(template, ["box"], {})])
    assert effective["properties"]["box"]["properties"]["tag"] == {"$ref": "#t"}
    validate_schema(effective)
    assert _paths(effective, {"box": {"tag": 1}}) == ["$.box.tag"]


async def test_compose_refuses_a_duplicate_anchor_across_attachments() -> None:
    first = validate_template(_doc(name="a", schema=_ANCHOR_FRAGMENT))
    second = validate_template(_doc(name="b", schema=_ANCHOR_FRAGMENT))
    with pytest.raises(SchemaValidationError, match="declared more than once"):
        compose_effective_schema(_BASE, [(first, ["a"], {}), (second, ["b"], {})])


async def test_compose_refuses_a_fragment_id_placed_below_the_root() -> None:
    template = validate_template(
        _doc(name="m", schema={"$id": "urn:example:box", "type": "object", "properties": {"tag": {"type": "string"}}})
    )
    with pytest.raises(SchemaValidationError, match="below the root is not allowed: the schema is one resource"):
        compose_effective_schema(_BASE, [(template, ["box"], {})])


async def test_compose_leaves_ref_shaped_data_untouched() -> None:
    fragment = {"type": "object", "properties": {"link": {"const": {"$ref": "#"}}}}
    template = validate_template(_doc(name="m", schema=fragment))
    effective = compose_effective_schema(_BASE, [(template, ["box"], {})])
    assert effective["properties"]["box"]["properties"]["link"] == {"const": {"$ref": "#"}}
    assert _paths(effective, {"box": {"link": {"$ref": "#"}}}) == []


async def test_compose_refuses_an_anchor_name_shared_with_a_dynamic_anchor_across_attachments() -> None:
    first = validate_template(_doc(name="a", schema=_ANCHOR_FRAGMENT))
    second = validate_template(
        _doc(
            name="b",
            schema={
                "type": "object",
                "properties": {"tag": {"$ref": "#t"}},
                "$defs": {"t": {"$dynamicAnchor": "t", "type": "integer"}},
            },
        )
    )
    for order in ([(first, ["a"], {}), (second, ["b"], {})], [(second, ["b"], {}), (first, ["a"], {})]):
        with pytest.raises(SchemaValidationError, match="declared more than once"):
            compose_effective_schema(_BASE, order)


@pytest.mark.parametrize("ref", ["#", "#/properties", "#/$defs"])
async def test_compose_root_attach_refuses_a_ref_that_cannot_keep_its_meaning(ref: str) -> None:
    template = validate_template(
        _doc(
            name="m",
            schema={
                "type": "object",
                "properties": {"tag": {"type": "string"}, "child": {"$ref": ref}},
                "required": ["tag"],
                "$defs": {"t": {"type": "string"}},
            },
        )
    )
    base = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
    with pytest.raises(AttachConflictError, match=re.escape(f"carries $ref '{ref}'") + ".*attach it at a path"):
        compose_effective_schema(base, [(template, [], {})])


async def test_compose_root_attach_keeps_property_and_defs_refs() -> None:
    template = validate_template(
        _doc(
            name="m",
            schema={
                "type": "object",
                "properties": {"tag": {"$ref": "#/$defs/t"}, "copy": {"$ref": "#/properties/tag"}},
                "$defs": {"t": {"type": "string"}},
            },
        )
    )
    effective = compose_effective_schema(_BASE, [(template, [], {})])
    assert _paths(effective, {"tag": 1, "copy": 2}) == ["$.copy", "$.tag"]


_POINTER_TARGET_FRAGMENT = {
    "type": "object",
    "properties": {"a": {"$ref": "#/x/t"}},
    "x": {"t": {"properties": {"c": {"$ref": "#"}}}},
}


async def test_compose_rebases_refs_inside_a_pointer_target() -> None:
    template = validate_template(_doc(name="m", schema=_POINTER_TARGET_FRAGMENT))
    effective = compose_effective_schema(_BASE, [(template, ["box"], {})])
    box = effective["properties"]["box"]
    assert box["properties"]["a"] == {"$ref": "#/properties/box/x/t"}
    assert box["x"]["t"]["properties"]["c"] == {"$ref": "#/properties/box"}
    # ``c`` is the fragment's root again, never the state's: a base field name inside it is free.
    assert _paths(effective, {"box": {"a": {"c": {"n": "s"}}}}) == []


async def test_compose_root_attach_refuses_a_root_ref_inside_a_pointer_target() -> None:
    fragment = {
        "type": "object",
        "properties": {"a": {"$ref": "#/properties/a/x/t", "x": {"t": {"properties": {"c": {"$ref": "#"}}}}}},
    }
    template = validate_template(_doc(name="m", schema=fragment))
    with pytest.raises(AttachConflictError, match=re.escape("carries $ref '#'")):
        compose_effective_schema(_BASE, [(template, [], {})])


async def test_compose_refuses_a_fragment_ref_cycle() -> None:
    fragment = {"type": "object", "properties": {"v": {"$ref": "#/$defs/x"}}, "$defs": {"x": {"$ref": "#/$defs/x"}}}
    template = validate_template(_doc(name="m", schema={"type": "object", "properties": {"v": {"type": "string"}}}))
    # Built past the upload check, so the composer itself is what refuses the cycle.
    cyclic = dataclasses.replace(template, schema=fragment)
    with pytest.raises(SchemaValidationError, match="cycle"):
        compose_effective_schema(_BASE, [(cyclic, ["box"], {})])


async def test_compose_checks_a_large_fragment_a_bounded_number_of_times(monkeypatch: pytest.MonkeyPatch) -> None:
    big = {"type": "object", "properties": {f"f{i}": {"type": "string"} for i in range(200)}}
    fragment = {
        "type": "object",
        "properties": {f"p{i}": {"$ref": "#/$defs/big"} for i in range(300)},
        "$defs": {"big": big},
    }
    template = validate_template(_doc(name="m", schema=fragment))
    calls: list[str] = []
    original = Draft202012Validator.check_schema.__func__  # type: ignore[attr-defined]

    def counting(cls, schema, format_checker=None):
        calls.append("fragment")
        return original(cls, schema)

    def rules(schema, validator, *, subject):
        calls.append("composed")
        return evaluated_subschemas(schema, validator, subject=subject)

    monkeypatch.setattr(Draft202012Validator, "check_schema", classmethod(counting))
    monkeypatch.setattr(schema_rules, "evaluated_subschemas", rules)
    compose_effective_schema(_BASE, [(template, ["box"], {})])
    assert calls == ["fragment", "composed"]


async def test_compose_root_attach_refuses_a_root_type_its_parameters_make_non_object() -> None:
    template = validate_template(
        _doc(
            name="m",
            schema={"type": {"$parameter": "t"}, "properties": {"a": {"type": "string"}}, "required": ["a"]},
            parameters={"t": {"schema": {"type": "string"}, "default": "object"}},
        )
    )
    with pytest.raises(AttachConflictError, match="template 'm' at the root has root type 'array'"):
        compose_effective_schema(_BASE, [(template, [], {"t": "array"})])


@pytest.mark.parametrize("keyword", ["enum", "const"])
async def test_compose_refuses_rebasing_a_ref_inside_a_const_or_enum_value(keyword: str) -> None:
    value = {"$ref": "#/$defs/s"}
    target = "#/properties/k/enum/0" if keyword == "enum" else "#/properties/k/const"
    fragment = {
        "type": "object",
        "properties": {"t": {"$ref": target}, "k": {keyword: [value] if keyword == "enum" else value}},
        "$defs": {"s": {"type": "string"}},
    }
    template = validate_template(_doc(name="m", schema=fragment))
    with pytest.raises(SchemaValidationError, match=re.escape("template 'm'") + ".*" + re.escape("'#/$defs/s'")):
        compose_effective_schema(_BASE, [(template, ["box"], {})])


async def test_compose_root_attach_merges_defs_and_drops_annotations() -> None:
    template = validate_template(
        _doc(
            name="m",
            schema={
                "type": "object",
                "description": "a root fragment",
                "properties": {"tag": {"$ref": "#/$defs/t"}},
                "required": ["tag"],
                "$defs": {"t": {"type": "string"}},
            },
        )
    )
    effective = compose_effective_schema(_BASE, [(template, [], {})])
    assert effective == {
        "type": "object",
        "properties": {"n": {"type": "integer"}, "tag": {"$ref": "#/$defs/t"}},
        "required": ["tag"],
        "$defs": {"t": {"type": "string"}},
    }
    assert _paths(effective, {"tag": 1}) == ["$.tag"]


async def test_compose_root_attach_refuses_a_colliding_defs_key() -> None:
    base = {**_BASE, "$defs": {"t": {"type": "integer"}}}
    template = validate_template(
        _doc(
            name="m",
            schema={"type": "object", "properties": {"tag": {"$ref": "#/$defs/t"}}, "$defs": {"t": {"type": "string"}}},
        )
    )
    with pytest.raises(AttachConflictError, match="'m' at the root collides with existing \\$defs key 't'"):
        compose_effective_schema(base, [(template, [], {})])


@pytest.mark.parametrize(("keyword", "value"), [("allOf", [{"required": ["tag"]}]), ("additionalProperties", False)])
async def test_compose_root_attach_refuses_a_root_keyword_it_cannot_merge(keyword: str, value: object) -> None:
    template = validate_template(
        _doc(name="m", schema={"type": "object", "properties": {"tag": {"type": "string"}}, keyword: value})
    )
    with pytest.raises(AttachConflictError, match=f"carries '{keyword}' at its root"):
        compose_effective_schema(_BASE, [(template, [], {})])


_D2020 = "https://json-schema.org/draft/2020-12/schema"


async def _dialect_template() -> StateTemplate:
    return validate_template(
        _doc(
            name="m",
            schema={
                "$schema": {"$parameter": "d"},
                "type": "object",
                "properties": {"a": {"type": "object", "dependencies": {"x": ["y"]}}},
            },
            parameters={"d": {"schema": {"type": "string"}, "default": _D2020}},
        )
    )


async def test_compose_root_attach_refuses_a_root_schema_dialect_its_parameters_set() -> None:
    draft_07 = "http://json-schema.org/draft-07/schema#"
    with pytest.raises(
        SchemaValidationError, match=re.escape("template 'm'") + ".*" + re.escape(f"$schema {draft_07!r}")
    ):
        compose_effective_schema(_BASE, [(await _dialect_template(), [], {"d": draft_07})])


@pytest.mark.parametrize("dialect", [_D2020, _D2020 + "#"])
async def test_compose_root_attach_drops_a_draft_2020_12_root_schema(dialect: str) -> None:
    effective = compose_effective_schema(_BASE, [(await _dialect_template(), [], {"d": dialect})])
    assert "$schema" not in effective
    assert _paths(effective, {"a": {"x": 1}}) == []  # ``dependencies`` is not a 2020-12 keyword


async def test_compose_injects_trace_under_tracing_mount() -> None:
    base = {"type": "object", "properties": {}}
    template = validate_template(
        _doc(name="m", schema={"type": "object", "properties": {"y": {"type": "integer"}}}, trace={"enabled": True})
    )
    effective = compose_effective_schema(base, [(template, ["sub"], {})])
    sub = effective["properties"]["sub"]
    assert "_trace" in sub["properties"]
    # ``meta`` is a nullable object: a writer with no provenance bag (a hook/schedule/api
    # door, a builtin ``state_*`` tool) stamps ``meta=None``, while ``at`` is always a string.
    assert sub["properties"]["_trace"]["properties"]["meta"] == {"type": ["object", "null"]}
    assert sub["properties"]["_trace"]["properties"]["at"] == {"type": "string"}


async def test_a_composed_schema_a_validator_cannot_use_is_refused() -> None:
    # The template is valid on its own; the attach parameter makes the composed document unusable.
    template = validate_template(
        {
            "kind": "state-template",
            "name": "shape",
            "parameters": {"shape": {"schema": {"type": "object"}}},
            "schema": {"type": "object", "properties": {"a": {"$parameter": "shape"}}},
        }
    )
    base = {"type": "object", "properties": {"n": {"type": "integer"}}}
    nan_bound = {"type": "number", "maximum": float("nan")}
    with pytest.raises(SchemaValidationError, match=re.escape("state schema property 'box' ")) as raised:
        compose_effective_schema(base, [(template, ["box"], {"shape": nan_bound})])
    assert "that is not a finite number (nan)" in str(raised.value)


def test_a_base_schema_whose_root_id_names_a_meta_schema_is_refused_at_compose() -> None:
    with pytest.raises(SchemaValidationError, match="names a JSON Schema meta-schema"):
        compose_effective_schema({"$id": _APPLICATOR, "type": "object", "properties": {"m": {"$ref": _M20}}}, [])


async def test_compose_a_tracing_root_attach_admits_the_stamp_in_the_states_own_objects() -> None:
    base = {
        "type": "object",
        "properties": {
            "profile": {"type": "object", "properties": {"n": {"type": "integer"}}, "additionalProperties": False}
        },
        "additionalProperties": False,
    }
    template = validate_template(
        _doc(name="m", schema={"type": "object", "properties": {"y": {"maxProperties": 1}}}, trace={"enabled": True})
    )
    effective = compose_effective_schema(base, [(template, [], {})])
    stamp = {"at": "2026-01-01T00:00:00Z"}
    assert _paths(effective, {"_trace": stamp, "profile": {"n": 1, "_trace": stamp}, "y": {"a": 1}}) == []
    assert _paths(effective, {"profile": {"m": 1}}) == ["$.profile"]
    assert _paths(effective, {"y": {"a": 1, "_trace": stamp}}) == []
    assert _paths(effective, {"y": {"a": 1, "b": 2}}) == ["$.y"]


async def test_compose_a_tracing_root_attach_counts_the_keys_of_an_unstamped_object_as_the_state_does() -> None:
    base = {"type": "object", "properties": {"picks": {"type": "object", "maxProperties": 2}}}
    template = validate_template(_doc(name="m", trace={"enabled": True}))
    effective = compose_effective_schema(base, [(template, [], {})])
    assert _paths(effective, {"picks": {"a": 1, "b": 2}}) == []
    assert _paths(effective, {"picks": {"a": 1, "b": 2, "c": 3}}) == ["$.picks"]


async def test_compose_a_tracing_root_attach_refuses_a_state_that_declares_the_stamps_name() -> None:
    template = validate_template(_doc(name="m", trace={"enabled": True}))
    base = {"type": "object", "properties": {"_trace": {"type": "string"}}}
    with pytest.raises(AttachConflictError, match="collides with existing property '_trace'"):
        compose_effective_schema(base, [(template, [], {})])


async def test_compose_root_attach_refuses_an_identifier_and_says_to_remove_it() -> None:
    template = validate_template(_doc(name="m", schema={"$id": "https://a.example/s", "type": "object"}))
    with pytest.raises(AttachConflictError, match=re.escape("carries '$id' at its root")) as refused:
        compose_effective_schema(_BASE, [(template, [], {})])
    assert "remove it" in str(refused.value)
    assert "attach it at a path" not in str(refused.value)
