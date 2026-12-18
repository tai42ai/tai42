"""pydantic_model: JSON-Schema -> pydantic model conversion.

Exercises every structural branch (objects, arrays, refs, $defs, anyOf/allOf/
oneOf, enum/const, nullable unions, additionalProperties maps, name sanitization,
'not'/typeless fallbacks, empty-union rejection, recursion depth) by building the
model and checking it validates as the schema describes.
"""

from typing import Any

import pytest
from pydantic import BaseModel, ValidationError
from pydantic.experimental.missing_sentinel import MISSING

from tai42_kit.utils.data.json_schema_util import json_schema_to_pydantic_model as build


def test_scalar_types_map():
    assert build({"type": "string"}) is str
    assert build({"type": "integer"}) is int
    assert build({"type": "number"}) is float
    assert build({"type": "boolean"}) is bool


def test_typeless_and_not_fall_back_to_any():
    from typing import Any

    assert build({}) is Any
    assert build({"not": {"type": "string"}}) is Any


def test_object_required_and_optional_fields():
    from typing import Any

    model = build(
        {
            "type": "object",
            "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
            "required": ["name"],
        },
        "Person",
    )
    assert issubclass(model, BaseModel)
    # The model is built dynamically from the schema, so its concrete field
    # attributes are not statically known.
    inst: Any = model(name="ada")
    assert inst.name == "ada"
    # 'age' is optional (absent from required) and its type admits no null, so an
    # omitted 'age' is the MISSING sentinel and is excluded from every dump.
    assert inst.age is MISSING
    assert inst.model_dump() == {"name": "ada"}
    assert inst.model_dump(exclude_unset=True) == {"name": "ada"}
    with pytest.raises(ValidationError):
        model()  # missing required 'name'


def test_optional_non_nullable_property_refuses_explicit_null():
    # The property's authored type admits no null, so an explicit null is refused —
    # the contract the model is shown (bare type, no null member) is the one enforced.
    model = build(
        {"type": "object", "properties": {"tags": {"type": "array", "items": {"type": "string"}}}},
        "Optional",
    )
    prop = model.model_json_schema()["properties"]["tags"]
    assert prop == {"type": "array", "items": {"type": "string"}, "title": "Tags"}
    assert "tags" not in model.model_json_schema().get("required", [])
    with pytest.raises(ValidationError) as excinfo:
        model(tags=None)
    # The refusal names the property and its authored type alone.
    assert [(e["loc"], e["type"]) for e in excinfo.value.errors()] == [(("tags",), "list_type")]


def test_optional_nullable_property_keeps_its_null_member():
    # A property whose authored type DOES admit null stays nullable and accepts null.
    model = build(
        {"type": "object", "properties": {"note": {"type": ["string", "null"]}}},
        "Nullable",
    )
    prop = model.model_json_schema()["properties"]["note"]
    assert {"type": "null"} in prop["anyOf"]
    assert "default" not in prop
    assert model(note=None).note is None
    assert model().model_dump() == {}


def test_optional_property_constraint_survives_without_a_null_member():
    model = build(
        {"type": "object", "properties": {"tags": {"type": "array", "items": {"type": "string"}, "minItems": 2}}},
        "Constrained",
    )
    prop = model.model_json_schema()["properties"]["tags"]
    assert prop["minItems"] == 2
    assert "anyOf" not in prop
    with pytest.raises(ValidationError):
        model(tags=["only-one"])


def test_optional_ref_property_resolves_and_refuses_null():
    model = build(
        {
            "type": "object",
            "properties": {"inner": {"type": "object", "properties": {"a": {"type": "integer"}}}},
        },
        "Ref",
    )
    assert model(inner={"a": 1}).inner.a == 1
    with pytest.raises(ValidationError):
        model(inner=None)


def test_an_authored_default_its_type_admits_is_the_fields_default():
    model = build(
        {"type": "object", "properties": {"n": {"type": "integer", "default": 7, "minimum": 1}}},
        "WithDefault",
    )
    inst: Any = model()
    assert inst.n == 7
    assert inst.model_fields_set == set()
    assert inst.model_dump(exclude_unset=True) == {}
    assert model.model_json_schema()["properties"]["n"] == {"type": "integer", "default": 7, "minimum": 1, "title": "N"}


def test_a_value_given_equal_to_an_authored_default_is_kept_as_supplied():
    model = build({"type": "object", "properties": {"n": {"type": "integer", "default": 7}}}, "GivenDefault")
    assert model(n=7).model_dump(exclude_unset=True) == {"n": 7}


def test_a_null_authored_default_on_a_nullable_property_is_its_default():
    model = build({"type": "object", "properties": {"note": {"type": ["string", "null"], "default": None}}}, "Note")
    assert model().note is None
    assert model.model_json_schema()["properties"]["note"]["default"] is None
    assert model(note=None).model_dump(exclude_unset=True) == {"note": None}


@pytest.mark.parametrize(
    ("prop", "given"),
    [
        pytest.param({"type": "string", "default": None}, None, id="null-on-a-string"),
        pytest.param({"type": "integer", "default": "auto"}, "auto", id="string-on-an-integer"),
        pytest.param({"type": "integer", "default": 0, "minimum": 1}, 0, id="value-below-its-minimum"),
    ],
)
def test_an_authored_default_its_type_refuses_is_neither_advertised_nor_admitted(prop: dict[str, Any], given: Any):
    model = build({"type": "object", "properties": {"p": prop}}, "MisfitDefault")
    advertised = model.model_json_schema()["properties"]["p"]
    assert "default" not in advertised
    assert advertised == {key: value for key, value in prop.items() if key != "default"} | {"title": "P"}
    # Omitted, the property holds no value at all and stays out of every dump.
    inst: Any = model()
    assert inst.p is MISSING
    assert inst.model_dump() == {}
    # The refused default given explicitly is refused like any other value of the wrong type.
    with pytest.raises(ValidationError):
        model(p=given)


def test_a_property_with_a_refused_authored_default_validates_every_other_value_by_its_type():
    model = build({"type": "object", "properties": {"n": {"type": "integer", "default": "auto"}}}, "MisfitOther")
    assert model(n="7").model_dump(exclude_unset=True) == {"n": 7}
    with pytest.raises(ValidationError) as excinfo:
        model(n="other")
    assert [(e["loc"], e["type"]) for e in excinfo.value.errors()] == [(("n",), "int_parsing")]


def test_a_refused_authored_default_leaves_the_given_schema_as_authored():
    schema = {"type": "object", "properties": {"s": {"type": "string", "default": None}}}
    build(schema, "Untouched")
    assert schema == {"type": "object", "properties": {"s": {"type": "string", "default": None}}}


def test_a_root_object_named_by_its_title_resolves_a_reference_to_itself():
    schema = {
        "title": "Loop",
        "type": "object",
        "properties": {"child": {"anyOf": [{"$ref": "#/$defs/Loop"}, {"type": "null"}], "default": None}},
    }
    model = build(schema)
    inst: Any = model(child={"child": {}})
    assert model.__name__ == "Loop"
    assert isinstance(inst.child, model)
    assert inst.child.child.child is None
    assert model().child is None


_MODEL_DEFAULTS = {
    "type": "object",
    "properties": {
        "ob": {"type": "object", "properties": {"x": {"type": "integer"}}, "default": {"x": 1}},
        "items": {
            "type": "array",
            "items": {"type": "object", "properties": {"x": {"type": "integer"}}},
            "default": [{"x": 1}],
        },
        "ref": {"$ref": "#/$defs/Pair", "default": {"k": "a"}},
    },
    "$defs": {"Pair": {"type": "object", "properties": {"k": {"type": "string"}}}},
}


def test_a_property_given_a_value_equal_to_its_object_default_keeps_the_value_supplied():
    model = build(_MODEL_DEFAULTS, "ModelDefaults")
    inst: Any = model(ob={"x": "1"}, items=[{"x": 1}], ref={"k": "a"})
    assert inst.model_dump(exclude_unset=True) == {"ob": {"x": 1}, "items": [{"x": 1}], "ref": {"k": "a"}}
    assert model().model_dump(exclude_unset=True) == {}


def test_a_property_given_a_value_other_than_its_object_default_holds_the_validated_value():
    model = build(_MODEL_DEFAULTS, "ModelOthers")
    inst: Any = model(ob={"x": "2"}, items=[], ref={"k": "b"})
    assert inst.ob.x == 2
    assert inst.model_dump(exclude_unset=True) == {"ob": {"x": 2}, "items": [], "ref": {"k": "b"}}


def test_a_property_with_an_object_default_advertises_the_default_as_authored():
    schema = build(_MODEL_DEFAULTS, "ModelSchema").model_json_schema()
    assert {name: prop["default"] for name, prop in schema["properties"].items()} == {
        "ob": {"x": 1},
        "items": [{"x": 1}],
        "ref": {"k": "a"},
    }


# ``Node`` refers to itself and ``Edge`` to ``Node`` defined around it, so their defaults are
# checked against models that exist only once the whole schema is converted.
_RECURSIVE_DEFAULTS = {
    "type": "object",
    "$defs": {
        "Edge": {
            "type": "object",
            "properties": {
                "to": {"$ref": "#/$defs/Node", "default": None},
                "via": {"type": "array", "items": {"$ref": "#/$defs/Node"}, "default": []},
            },
        },
        "Node": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "default": "root"},
                "children": {"type": "array", "items": {"$ref": "#/$defs/Node"}, "default": [{"name": 5}]},
                "parent": {"anyOf": [{"$ref": "#/$defs/Node"}, {"type": "null"}], "default": None},
                "edges": {"type": "array", "items": {"$ref": "#/$defs/Edge"}, "default": [{}]},
            },
        },
    },
    "properties": {"root": {"$ref": "#/$defs/Node"}},
}


def test_authored_defaults_in_recursive_definitions_are_checked_against_the_finished_models():
    model = build(_RECURSIVE_DEFAULTS, "Tree")
    defs = model.model_json_schema()["$defs"]
    node, edge = defs["Node"]["properties"], defs["Edge"]["properties"]
    assert (node["name"]["default"], node["parent"]["default"], node["edges"]["default"]) == ("root", None, [{}])
    assert edge["via"]["default"] == []
    # A child named by an integer and a null for a non-nullable ``Node`` are refused defaults.
    assert "default" not in node["children"]
    assert "default" not in edge["to"]
    inst: Any = model(root={"children": [{"name": "a"}]})
    assert inst.root.name == "root"
    assert inst.root.children[0].parent is None


def test_array_of_objects():
    model = build(
        {
            "type": "object",
            "properties": {
                "items": {"type": "array", "items": {"type": "object", "properties": {"x": {"type": "integer"}}}}
            },
            "required": ["items"],
        },
        "HasList",
    )
    inst = model(items=[{"x": 1}, {"x": 2}])
    assert [i.x for i in inst.items] == [1, 2]


def test_array_without_items_is_list_any():
    from typing import Any, get_args, get_origin

    out = build({"type": "array"})
    assert get_origin(out) is list
    assert get_args(out) == (Any,)


def test_additional_properties_map():
    from typing import get_args, get_origin

    out = build({"type": "object", "additionalProperties": {"type": "integer"}}, "Map")
    assert get_origin(out) is dict
    assert get_args(out) == (str, int)


def test_additional_properties_true_sets_extra_allow_config():
    model = build(
        {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": True},
        "Loose",
    )
    # The additionalProperties=True branch flips the model's extra policy to allow.
    assert model.model_config.get("extra") == "allow"
    assert model(a="x").a == "x"


def test_additional_properties_true_retains_extra_keys():
    model = build(
        {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": True},
        "LooseRetain",
    )
    # extra='allow' is passed into create_model, so pydantic actually keeps the
    # unknown keys instead of discarding them.
    inst = model.model_validate({"a": "x", "b": 1, "c": [1, 2]})
    assert inst.a == "x"
    assert inst.__pydantic_extra__ == {"b": 1, "c": [1, 2]}
    assert inst.model_dump() == {"a": "x", "b": 1, "c": [1, 2]}


def test_additional_properties_false_forbids_extra_keys():
    model = build(
        {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": False},
        "Forbid",
    )
    # Explicit additionalProperties:false maps to pydantic extra='forbid'.
    assert model.model_config.get("extra") == "forbid"
    assert model.model_validate({"a": "x"}).a == "x"
    with pytest.raises(ValidationError):
        model.model_validate({"a": "x", "b": 1})


def test_additional_properties_absent_keeps_extra_keys():
    # JSON Schema: an absent additionalProperties allows any undeclared key.
    model = build({"type": "object", "properties": {"a": {"type": "string"}}}, "Open")
    inst = model.model_validate({"a": "x", "b": 1})
    assert inst.model_dump() == {"a": "x", "b": 1}


@pytest.mark.parametrize(
    "object_schema",
    [{"type": "object"}, {"type": "object", "properties": {}}],
    ids=["bare-object", "empty-properties"],
)
def test_object_without_declared_properties_keeps_every_key(object_schema):
    model = build(object_schema, "Bag")
    assert model.model_validate({"k": 1, "n": {"m": [1]}}).model_dump() == {"k": 1, "n": {"m": [1]}}


@pytest.mark.parametrize(
    "object_schema",
    [{"type": "object"}, {"type": "object", "properties": {}}, {"type": "object", "properties": {"a": {}}}],
    ids=["bare-object", "empty-properties", "declared-property"],
)
def test_nested_object_without_additional_properties_keeps_extra_keys(object_schema):
    model = build(
        {
            "type": "object",
            "properties": {
                "inner": object_schema,
                "items": {"type": "array", "items": object_schema},
            },
        },
        "Outer",
    )
    value = {"inner": {"a": 1, "k": "v"}, "items": [{"a": 2, "k": "w"}]}
    assert model.model_validate(value).model_dump(exclude_defaults=True) == value


def test_nested_additional_properties_false_refuses_an_undeclared_key():
    model = build(
        {
            "type": "object",
            "properties": {
                "inner": {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": False}
            },
        },
        "OuterStrict",
    )
    assert model.model_validate({"inner": {"a": "x"}}).model_dump() == {"inner": {"a": "x"}}
    with pytest.raises(ValidationError) as excinfo:
        model.model_validate({"inner": {"a": "x", "k": 1}})
    assert excinfo.value.errors()[0]["type"] == "extra_forbidden"
    assert excinfo.value.errors()[0]["loc"] == ("inner", "k")


@pytest.mark.parametrize(
    "object_schema",
    [
        {"type": "object", "additionalProperties": {}},
        {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": {}},
    ],
    ids=["no-properties", "with-properties"],
)
def test_additional_properties_empty_schema_allows_any_extra_key(object_schema):
    # ``{}`` is the schema every value satisfies, so it allows every undeclared key.
    model = build({"type": "object", "properties": {"inner": object_schema}}, "OpenValues")
    value = {"inner": {"a": "x", "k": [1, "two"]}}
    assert model.model_validate(value).model_dump(exclude_defaults=True) == value


def test_additional_properties_schema_validates_extras_alongside_properties():
    model = build(
        {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": {"type": "integer"}},
        "TypedExtras",
    )
    assert model.model_validate({"a": "x", "k": 3}).model_dump() == {"a": "x", "k": 3}
    with pytest.raises(ValidationError) as excinfo:
        model.model_validate({"a": "x", "k": "not-a-number"})
    assert excinfo.value.errors()[0]["loc"] == ("k",)
    assert model.model_json_schema()["additionalProperties"] == {"type": "integer"}


def test_allof_keeps_extra_keys_when_no_branch_forbids_them():
    model = build(
        {
            "allOf": [
                {"type": "object", "properties": {"a": {"type": "string"}}},
                {"type": "object", "properties": {"b": {"type": "integer"}}},
            ]
        },
        "MergedOpen",
    )
    assert model.model_validate({"a": "x", "b": 1, "k": True}).model_dump() == {"a": "x", "b": 1, "k": True}


def test_allof_refuses_an_undeclared_key_when_a_branch_forbids_them():
    model = build(
        {
            "allOf": [
                {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": False},
                {"type": "object", "properties": {"b": {"type": "integer"}}},
            ]
        },
        "MergedStrict",
    )
    assert model.model_validate({"a": "x", "b": 1}).model_dump() == {"a": "x", "b": 1}
    with pytest.raises(ValidationError):
        model.model_validate({"a": "x", "b": 1, "k": True})


def test_enum_and_const_become_literals():
    from typing import Literal, get_args

    assert set(get_args(build({"enum": ["a", "b"]}))) == {"a", "b"}
    assert build({"const": "fixed"}) == Literal["fixed"]


def test_nullable_single_type():
    from typing import get_args

    out = build({"type": ["string", "null"]})
    assert type(None) in get_args(out)
    assert str in get_args(out)


def test_nullable_multi_type_union():
    from typing import get_args

    out = build({"type": ["string", "integer", "null"]})
    args = get_args(out)
    assert str in args
    assert int in args
    assert type(None) in args


def test_type_list_without_null_is_union():
    from typing import get_args

    out = build({"type": ["string", "integer"]})
    assert set(get_args(out)) == {str, int}


def test_nullable_object_is_optional_model():
    from typing import get_args

    out = build({"type": ["object", "null"], "properties": {"x": {"type": "integer"}}}, "MaybeObj")
    non_null = [a for a in get_args(out) if a is not type(None)]
    assert issubclass(non_null[0], BaseModel)


def test_nullable_array():
    from typing import get_args

    out = build({"type": ["array", "null"], "items": {"type": "string"}}, "MaybeArr")
    assert type(None) in get_args(out)


def test_anyof_union():
    from typing import get_args

    out = build({"anyOf": [{"type": "string"}, {"type": "integer"}]}, "AnyVal")
    assert set(get_args(out)) == {str, int}


def test_oneof_union():
    from typing import get_args

    out = build({"oneOf": [{"type": "string"}, {"type": "boolean"}]}, "OneVal")
    assert set(get_args(out)) == {str, bool}


def test_allof_merges_base_models():
    schema = {
        "allOf": [
            {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]},
            {"type": "object", "properties": {"b": {"type": "integer"}}, "required": ["b"]},
        ]
    }
    model = build(schema, "Merged")
    inst = model(a="x", b=3)
    assert inst.a == "x"
    assert inst.b == 3


def test_allof_without_models_falls_back_to_any():
    from typing import Any

    # allOf members that aren't object models leave nothing to merge -> Any.
    assert build({"allOf": [{"type": "string"}]}, "NoBase") is Any


def test_ref_and_defs_resolve():
    schema = {
        "type": "object",
        "$defs": {"Inner": {"type": "object", "properties": {"v": {"type": "integer"}}, "required": ["v"]}},
        "properties": {"inner": {"$ref": "#/$defs/Inner"}},
        "required": ["inner"],
    }
    model = build(schema, "Outer")
    inst = model(inner={"v": 5})
    assert inst.inner.v == 5


def test_unresolved_ref_uses_forward_ref():
    from typing import ForwardRef

    out = build({"$ref": "#/$defs/Missing"})
    assert isinstance(out, ForwardRef)


@pytest.mark.filterwarnings("ignore:Field name .schema.:UserWarning")
def test_property_name_sanitized_with_alias():
    model = build(
        {"type": "object", "properties": {"$schema": {"type": "string"}}, "required": ["$schema"]},
        "Sani",
    )
    # The leading '$' is stripped for the python field name; the stripped 'schema' shadows a
    # pydantic BaseModel attribute so it is suffixed to 'schema_'. The alias keeps the original
    # wire name so validation/round-trip uses "$schema".
    assert "schema_" in model.model_fields
    inst = model.model_validate({"$schema": "v"})
    assert inst.model_dump(by_alias=True)["$schema"] == "v"


def test_property_name_reserved_word_gets_underscore_alias():
    model = build(
        {"type": "object", "properties": {"class": {"type": "string"}}, "required": ["class"]},
        "Reserved",
    )
    # 'class' is a python keyword -> field renamed to 'class_', alias preserves wire name.
    assert "class_" in model.model_fields
    inst = model.model_validate({"class": "c"})
    assert inst.model_dump(by_alias=True)["class"] == "c"


def test_property_name_shadowing_a_basemodel_attribute_gets_underscore_alias():
    # 'schema'/'copy'/'json' are pydantic BaseModel attributes; a field named one of them
    # warns (and under warnings-as-error, fails) at model creation. They are reserved like
    # keywords and builtins, so the field is suffixed and the alias preserves the wire name.
    model = build(
        {"type": "object", "properties": {"schema": {"type": "string"}}, "required": ["schema"]},
        "ShadowAttr",
    )
    assert "schema_" in model.model_fields
    inst = model.model_validate({"schema": "v"})
    assert inst.model_dump(by_alias=True)["schema"] == "v"


def test_property_name_in_the_protected_model_namespace_builds_and_round_trips():
    # 'model_dump' is a protected pydantic method name; a bare field named it RAISES at model
    # creation. It is suffixed to 'model_dump_' (still in the 'model_' namespace, but not a real
    # member), which the generated model's ``protected_namespaces=()`` config admits.
    model = build(
        {"type": "object", "properties": {"model_dump": {"type": "string"}}, "required": ["model_dump"]},
        "Protected",
    )
    assert "model_dump_" in model.model_fields
    inst = model.model_validate({"model_dump": "v"})
    assert inst.model_dump(by_alias=True)["model_dump"] == "v"


def test_digit_first_property_name_builds_and_round_trips():
    # A digit-first key sanitizes to a leading-underscore name, which pydantic
    # rejects; it must instead get a letter prefix while the alias keeps "1st".
    model = build(
        {"type": "object", "properties": {"1st": {"type": "string"}}, "required": ["1st"]},
        "DigitFirst",
    )
    assert "field_1st" in model.model_fields
    inst = model.model_validate({"1st": "v"})
    assert inst.field_1st == "v"
    assert inst.model_dump(by_alias=True)["1st"] == "v"


def test_sanitized_property_name_collision_raises():
    # "a-b" and "a_b" both sanitize to the field name "a_b"; keying fields by the
    # sanitized name would drop one property, so the collision must raise, naming
    # both original keys.
    schema = {
        "type": "object",
        "properties": {"a-b": {"type": "string"}, "a_b": {"type": "integer"}},
        "required": ["a-b", "a_b"],
    }
    with pytest.raises(ValueError, match=r"'a-b'.*'a_b'.*'a_b'"):
        build(schema, "Collide")


def test_leading_underscore_property_name_builds_and_round_trips():
    # A leading-underscore key is equally illegal as a pydantic field name and
    # gets the same letter prefix, with the alias preserving the wire key.
    model = build(
        {"type": "object", "properties": {"_meta": {"type": "string"}}, "required": ["_meta"]},
        "LeadingUnderscore",
    )
    assert "field__meta" in model.model_fields
    inst = model.model_validate({"_meta": "v"})
    assert inst.field__meta == "v"
    assert inst.model_dump(by_alias=True)["_meta"] == "v"


# --- empty-union rejection + recursion depth bound --------------------------


def test_empty_anyof_raises_named():
    # An empty anyOf would otherwise reach ``Union[()]`` -> opaque TypeError;
    # instead it raises a named ValueError citing the keyword.
    with pytest.raises(ValueError, match="anyOf"):
        build({"anyOf": []}, "EmptyAny")


def test_empty_oneof_raises_named():
    with pytest.raises(ValueError, match="oneOf"):
        build({"oneOf": []}, "EmptyOne")


def _nest_object(depth: int) -> dict:
    schema: dict = {"type": "object", "properties": {"leaf": {"type": "integer"}}}
    for _ in range(depth):
        schema = {"type": "object", "properties": {"child": schema}}
    return schema


def test_depth_bound_raises_named():
    deep = _nest_object(20)
    with pytest.raises(ValueError, match="max_depth"):
        build(deep, "Deep", max_depth=3)


def test_within_depth_bound_converts_fine():
    # The same schema converts cleanly when the bound is generous.
    model = build(_nest_object(20), "OkDeep", max_depth=100)
    assert issubclass(model, BaseModel)


def test_oneof_ceiling_is_plain_union_not_xor():
    # The documented structural ceiling: oneOf collapses to a plain Union, so the
    # converter-built model does NOT enforce exactly-one — a value matching BOTH
    # branches validates. The faithful validator is what enforces XOR.
    from typing import get_args

    out = build({"oneOf": [{"type": "string"}, {"type": "integer"}]}, "OneCeil")
    assert set(get_args(out)) == {str, int}
