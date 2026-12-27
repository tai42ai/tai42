"""pydantic_model: JSON-Schema -> pydantic model conversion.

Exercises every structural branch (objects, arrays, refs, $defs, anyOf/allOf/
oneOf, enum/const, nullable unions, additionalProperties maps, name sanitization,
'not'/typeless fallbacks, empty-union rejection, recursion depth) by building the
model and checking it validates as the schema describes.
"""

from typing import Any, get_type_hints

import pytest
from pydantic import MISSING, BaseModel, TypeAdapter, ValidationError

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


def test_a_list_of_the_null_type_alone_is_null():
    assert build({"type": ["null"]}) is type(None)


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


# --- limits: kept wherever the value stands, binding values of their own type ------


def _argument(prop: Any, **root: Any) -> type[BaseModel]:
    return build({"type": "object", "properties": {"v": prop}, **root}, "Tool")


def _refuses(model: Any, value: Any) -> bool:
    try:
        TypeAdapter(model).validate_python(value)
    except ValidationError:
        return True
    return False


_LIMITED = {"type": "integer", "minimum": 1, "maximum": 100}


@pytest.mark.parametrize(
    ("prop", "root", "wrap"),
    [
        pytest.param({"anyOf": [_LIMITED, {"type": "null"}]}, {}, lambda v: v, id="optional"),
        pytest.param({"oneOf": [{"type": "boolean"}, _LIMITED]}, {}, lambda v: v, id="union-member"),
        pytest.param({"$ref": "#/$defs/Limit"}, {"$defs": {"Limit": _LIMITED}}, lambda v: v, id="reference"),
        pytest.param({"type": "object", "additionalProperties": _LIMITED}, {}, lambda v: {"k": v}, id="map-value"),
        pytest.param(
            {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": _LIMITED},
            {},
            lambda v: {"k": v},
            id="undeclared-key-value",
        ),
        pytest.param({"type": "array", "items": {"anyOf": [_LIMITED]}}, {}, lambda v: [v], id="item-union-member"),
    ],
)
def test_a_limit_is_shown_and_checked_wherever_its_value_stands(prop: Any, root: Any, wrap: Any):
    model = _argument(prop, **root)
    assert "'maximum': 100" in str(model.model_json_schema())
    assert not _refuses(model, {"v": wrap(100)})
    assert _refuses(model, {"v": wrap(5000)})


@pytest.mark.parametrize(
    ("prop", "accepted", "refused"),
    [
        pytest.param({"type": ["string", "integer"], "minLength": 2}, ["ab", 5], ["a"], id="text-or-number"),
        pytest.param(
            {"type": ["string", "array"], "maxItems": 3},
            ["someone@example.com", [1, 2, 3]],
            [[1, 2, 3, 4]],
            id="or-list",
        ),
        pytest.param({"type": ["string", "null"], "maxLength": 2}, ["ab", None], ["abc"], id="text-or-null"),
        pytest.param({"enum": ["a", 5, None], "maximum": 9}, ["a", 5, None], [9, "b"], id="choices-of-several-types"),
    ],
)
def test_a_limit_binds_only_values_of_its_own_type(prop: Any, accepted: list[Any], refused: list[Any]):
    model = _argument(prop)
    assert [value for value in accepted if _refuses(model, {"v": value})] == []
    assert [value for value in refused if not _refuses(model, {"v": value})] == []


def test_a_choice_past_its_own_limit_is_refused():
    model = _argument({"type": "integer", "enum": [1, 200], "maximum": 100})
    assert not _refuses(model, {"v": 1})
    assert _refuses(model, {"v": 200})


def test_each_type_of_a_list_of_types_is_converted_as_it_would_be_alone():
    model = _argument(
        {"type": ["string", "array", "object"], "items": {"type": "string"}, "properties": {"n": {"type": "integer"}}}
    )
    shown = model.model_json_schema()["properties"]["v"]["anyOf"]
    assert {"type": "array", "items": {"type": "string"}} in shown
    assert not _refuses(model, {"v": ["a"]})
    assert _refuses(model, {"v": [1]})
    assert _refuses(model, {"v": {"n": "x"}})


# --- references ------------------------------------------------------------------


@pytest.mark.parametrize("keyword", ["$defs", "definitions"])
def test_definitions_are_read_alike_under_both_names(keyword: str):
    model = _argument(
        {"$ref": f"#/{keyword}/N"},
        **{keyword: {"N": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}}},
    )
    assert model(v={"n": 1}).model_dump() == {"v": {"n": 1}}
    assert _refuses(model, {"v": {}})


def test_a_reference_to_another_property_has_that_property_s_type():
    model = build(
        {
            "type": "object",
            "properties": {
                "b": {"$ref": "#/properties/a%20b"},
                "a b": {"type": "string", "maxLength": 2},
                "c": {"type": "array", "items": {"$ref": "#/properties/pair/prefixItems/1"}},
                "pair": {"type": "array", "prefixItems": [{"type": "string"}, {"type": "integer"}]},
            },
        },
        "Tool",
    )
    assert not _refuses(model, {"b": "ab", "c": [1]})
    assert _refuses(model, {"b": "abc"})
    assert _refuses(model, {"c": ["x"]})


def test_a_definition_named_like_a_builtin_and_listed_later_is_that_definition():
    model = _argument(
        {"$ref": "#/$defs/holder"},
        **{
            "$defs": {
                "holder": {"type": "object", "properties": {"inner": {"$ref": "#/$defs/list"}}},
                "list": {"type": "object", "properties": {"n": {"type": "integer"}}},
            }
        },
    )
    assert not _refuses(model, {"v": {"inner": {"n": 1}}})
    assert _refuses(model, {"v": {"inner": [1]}})


def test_a_definition_kept_inside_a_part_is_found_by_its_name():
    model = _argument(
        {
            "type": "object",
            "properties": {"n": {"$ref": "#/$defs/N"}},
            "$defs": {"N": {"type": "integer", "maximum": 3}},
        }
    )
    assert not _refuses(model, {"v": {"n": 3}})
    assert _refuses(model, {"v": {"n": 4}})


@pytest.mark.parametrize("order", [["Cat", "Pet"], ["Pet", "Cat"]])
def test_an_extending_type_has_its_base_s_fields_in_any_order(order: list[str]):
    types = {
        "Pet": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "friend": {"$ref": "#/$defs/Cat"}},
            "required": ["name"],
        },
        "Cat": {"allOf": [{"$ref": "#/$defs/Pet"}, {"type": "object", "properties": {"lives": {"type": "integer"}}}]},
    }
    model = build(
        {
            "type": "object",
            "properties": {name.lower(): {"$ref": f"#/$defs/{name}"} for name in order},
            "$defs": {name: types[name] for name in order},
        },
        "Tool",
    )
    assert not _refuses(model, {"cat": {"name": "a", "lives": 1, "friend": {"name": "b", "lives": 2}}})
    assert _refuses(model, {"cat": {"lives": 1}})
    assert _refuses(model, {"pet": {"name": "a", "friend": {"lives": 2}}})


def test_a_base_listed_beside_a_type_extending_it_adds_nothing():
    model = build(
        {
            "allOf": [{"$ref": "#/$defs/Pet"}, {"$ref": "#/$defs/Cat"}],
            "$defs": {
                "Pet": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
                "Cat": {"allOf": [{"$ref": "#/$defs/Pet"}], "properties": {"lives": {"type": "integer"}}},
            },
        },
        "Both",
    )
    assert not _refuses(model, {"name": "a", "lives": 1})
    assert _refuses(model, {"lives": 1})
    assert _refuses(model, {"name": "a", "lives": "x"})


def test_a_type_extending_itself_keeps_its_own_fields():
    model = _argument(
        {"$ref": "#/$defs/Loop"},
        **{"$defs": {"Loop": {"properties": {"n": {"type": "integer"}}, "allOf": [{"$ref": "#/$defs/Loop"}]}}},
    )
    assert not _refuses(model, {"v": {"n": 1}})
    assert _refuses(model, {"v": {"n": "x"}})


def test_a_type_extending_the_one_that_holds_it_has_its_fields():
    model = _argument(
        {"$ref": "#/$defs/Pet"},
        **{
            "$defs": {
                "Pet": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "friend": {"allOf": [{"$ref": "#/$defs/Pet"}, {"properties": {"since": {"type": "integer"}}}]},
                    },
                    "required": ["name"],
                }
            }
        },
    )
    assert not _refuses(model, {"v": {"name": "a", "friend": {"name": "b"}}})
    assert _refuses(model, {"v": {"name": "a", "friend": {"since": 1}}})


def test_a_long_chain_of_definitions_converts_in_any_order():
    last = 300
    chain = {f"D{i}": {"type": "array", "items": {"$ref": f"#/$defs/D{i + 1}"}} for i in range(last)}
    model = build(
        {
            "type": "object",
            "properties": {"near": {"$ref": f"#/$defs/D{last - 1}"}},
            "$defs": {**chain, f"D{last}": {"type": "integer"}},
        },
        "Chain",
    )
    assert not _refuses(model, {"near": [1]})
    assert _refuses(model, {"near": ["x"]})


def test_a_root_that_is_no_object_holds_the_types_of_its_references():
    types = build(
        {
            "type": "array",
            "items": {"$ref": "#/$defs/Maybe"},
            "$defs": {
                "Maybe": {"anyOf": [{"$ref": "#/$defs/Node"}, {"type": "null"}]},
                "Node": {"type": "object", "properties": {"n": {"type": "integer"}, "next": {"$ref": "#/$defs/Maybe"}}},
            },
        },
        "Nodes",
    )
    assert not _refuses(types, [{"n": 1, "next": {"n": 2, "next": None}}, None])
    assert _refuses(types, [{"next": {"n": "x"}}])


def test_a_reference_to_the_root_is_the_root_s_type_for_every_reader_of_the_model():
    model = build(
        {
            "type": "object",
            "properties": {"n": {"type": "integer"}, "children": {"type": "array", "items": {"$ref": "#"}}},
        },
        "Tree",
    )
    assert not _refuses(model, {"n": 1, "children": [{"n": 2, "children": []}]})
    assert _refuses(model, {"children": [{"n": "x"}]})
    assert get_type_hints(model)["children"] == list[model]


# --- properties beside a combinator ------------------------------------------------


def test_a_root_that_says_give_a_or_b_keeps_both():
    model = build(
        {
            "type": "object",
            "properties": {"a": {"type": "string"}, "b": {"type": "integer"}},
            "anyOf": [{"required": ["a"]}, {"required": ["b"]}],
        },
        "Either",
    )
    assert set(model.model_json_schema()["properties"]) == {"a", "b"}
    assert not _refuses(model, {"b": 1})
    assert _refuses(model, {"b": "x"})


@pytest.mark.parametrize("keyword", ["anyOf", "oneOf"])
def test_the_members_beside_an_object_s_properties_add_theirs_as_optional(keyword: str):
    model = build(
        {
            "type": "object",
            "properties": {"kind": {"type": "string"}},
            "required": ["kind"],
            keyword: [
                {"properties": {"kind": {"const": "x"}, "size": {"type": "integer"}}, "required": ["size"]},
                {"$ref": "#/$defs/Named"},
                {"properties": {"size": {"type": "null"}}},
            ],
            "$defs": {"Named": {"type": "object", "properties": {"name": {"type": "string"}}}},
        },
        "Kinds",
    )
    assert model.model_json_schema()["required"] == ["kind"]
    assert not _refuses(model, {"kind": "x", "size": 1})
    assert not _refuses(model, {"kind": "y", "size": None, "name": "n"})
    assert _refuses(model, {"kind": "x", "size": "large"})
    assert _refuses(model, {"kind": "y", "name": 1})


def test_an_object_that_refuses_other_keys_takes_none_from_its_members():
    model = build(
        {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "additionalProperties": False,
            "anyOf": [{"properties": {"b": {"type": "integer"}}}],
        },
        "Closed",
    )
    assert _refuses(model, {"a": "x", "b": 1})


def test_properties_beside_all_of_are_kept_with_its_members():
    model = _argument(
        {
            "type": ["object", "null"],
            "properties": {"a": {"type": "string"}},
            "required": ["a"],
            "allOf": [{"type": "object", "properties": {"b": {"type": "integer"}}, "required": ["b"]}],
        }
    )
    assert not _refuses(model, {"v": {"a": "x", "b": 1}})
    assert not _refuses(model, {"v": None})
    assert _refuses(model, {"v": {"b": 1}})
    assert _refuses(model, {"v": {"a": "x"}})


@pytest.mark.parametrize(
    "schema",
    [
        {"allOf": [{"$ref": "#/$defs/Base"}], "required": ["the-id"]},
        {
            "properties": {"n": {"type": "integer"}},
            "allOf": [{"$ref": "#/$defs/Base"}],
            "required": ["the-id", "n"],
        },
        {"allOf": [{"$ref": "#/$defs/Base"}, {"required": ["the-id"]}]},
    ],
    ids=["alone", "beside-a-property", "in-a-member"],
)
def test_a_base_s_property_the_extending_type_requires_is_required(schema: dict[str, Any]):
    base = {
        "type": "object",
        "properties": {"the-id": {"type": "string", "maxLength": 2, "description": "Which one.", "default": "a"}},
    }
    model = _argument(schema, **{"$defs": {"Base": base}})
    assert not _refuses(model, {"v": {"the-id": "ab", "n": 1}})
    assert _refuses(model, {"v": {"n": 1}})
    assert _refuses(model, {"v": {"the-id": "abc", "n": 1}})
    shown = TypeAdapter(get_type_hints(model, include_extras=True)["v"]).json_schema()
    assert "the-id" in shown["required"]
    assert shown["properties"]["the-id"]["description"] == "Which one."
    assert "default" not in shown["properties"]["the-id"]


# --- types that hold themselves --------------------------------------------------------


_ANY_NESTED = {"$ref": "#/$defs/Nested"}


@pytest.mark.parametrize(
    ("definitions", "accepted", "refused"),
    [
        pytest.param(
            {"Nested": {"anyOf": [{"type": "string"}, {"type": "array", "items": _ANY_NESTED}]}},
            ["a", [], ["a", [["b"]]]],
            [1, [[1]]],
            id="union",
        ),
        pytest.param({"Nested": {"type": "array", "items": _ANY_NESTED}}, [[], [[], [[]]]], ["a", [["a"]]], id="list"),
        pytest.param(
            {"Nested": {"type": "object", "additionalProperties": _ANY_NESTED}},
            [{}, {"a": {"b": {}}}],
            [1, {"a": {"b": 1}}],
            id="map",
        ),
        pytest.param(
            {
                "Nested": {"type": "array", "items": {"$ref": "#/$defs/Other"}},
                "Other": {"anyOf": [{"type": "integer"}, {"type": "object", "additionalProperties": _ANY_NESTED}]},
            },
            [[], [1, {"a": [2]}]],
            [["a"], [{"a": 1}]],
            id="through-another",
        ),
    ],
)
def test_a_type_that_holds_itself_is_converted(definitions: dict[str, Any], accepted: list[Any], refused: list[Any]):
    model = _argument(_ANY_NESTED, **{"$defs": definitions})
    # A reader of the annotation gets the same type as the model.
    read = TypeAdapter(get_type_hints(model, include_extras=True)["v"])
    assert "#/$defs/" in str(read.json_schema())
    for value in accepted:
        assert not _refuses(model, {"v": value})
        assert read.validate_python(value) == value
    for value in refused:
        assert _refuses(model, {"v": value})
        with pytest.raises(ValidationError):
            read.validate_python(value)


def test_a_root_that_holds_itself_is_shown_under_its_model_s_name():
    built = TypeAdapter(build({"anyOf": [{"type": "string"}, {"type": "array", "items": {"$ref": "#"}}]}, "Tree"))
    assert built.validate_python(["a", ["b"]]) == ["a", ["b"]]
    with pytest.raises(ValidationError):
        built.validate_python([[1]])
    assert list(built.json_schema()["$defs"]) == ["Tree"]


# --- patterns ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pattern", "accepted", "refused"),
    [
        pytest.param("^(?!x).*$", "ab", "xb", id="look-ahead"),
        pytest.param(r"^\p{L}+$", "שלום", "a1", id="unicode-class"),
    ],
)
def test_a_pattern_of_either_engine_is_shown_and_enforced(pattern: str, accepted: str, refused: str):
    model = _argument({"type": "string", "pattern": pattern})
    assert model.model_json_schema()["properties"]["v"]["pattern"] == pattern
    assert not _refuses(model, {"v": accepted})
    assert _refuses(model, {"v": refused})


@pytest.mark.parametrize("declared", [{}, {"a": {"type": "string"}}], ids=["alone", "beside-a-property"])
def test_a_key_of_a_declared_pattern_is_accepted_and_any_other_refused(declared: dict[str, Any]):
    model = build(
        {
            "type": "object",
            "properties": declared,
            "patternProperties": {
                "^x": {"type": "integer", "maximum": 3},
                "^(?=y)": {"type": "string"},
                "^z": False,
            },
            "additionalProperties": False,
        },
        "Keyed",
    )
    assert not _refuses(model, {"x1": 1, "y1": "t"} | dict.fromkeys(declared, "s"))
    assert _refuses(model, {"x1": 9})
    assert _refuses(model, {"x1": [1]})
    assert _refuses(model, {"other": 1})
    assert _refuses(model, {"z1": 1})


# --- boolean schemas, places of an array, names ------------------------------------------


def test_a_property_or_item_given_as_true_is_any_value():
    model = build(
        {"type": "object", "properties": {"any": True, "list": {"type": "array", "items": True}}, "required": ["any"]},
        "Free",
    )
    assert not _refuses(model, {"any": [1, "a"], "list": [None, {"k": 1}]})
    assert _refuses(model, {"list": []})


def test_a_property_given_as_false_is_refused_by_name():
    with pytest.raises(ValueError, match="Tool_v"):
        _argument(False)


def test_an_element_may_be_of_the_type_of_any_place_or_of_the_items():
    model = _argument({"type": "array", "prefixItems": [{"type": "string", "maxLength": 1}], "items": _LIMITED})
    assert not _refuses(model, {"v": ["a", 1]})
    assert _refuses(model, {"v": ["a", 1.5]})
    assert _refuses(model, {"v": ["ab", 1]})
    assert _refuses(model, {"v": ["a", 101]})
    free = _argument({"type": "array", "prefixItems": [True], "items": {"type": "integer"}})
    assert not _refuses(free, {"v": [None, 1]})


def test_property_names_of_any_script_stay_apart():
    model = build(
        {"type": "object", "properties": {"שם": {"type": "string"}, "גל": {"type": "integer"}}, "required": ["שם"]},
        "Named",
    )
    assert set(model.model_fields) == {"שם", "גל"}
    assert not _refuses(model, {"שם": "a", "גל": 1})
    assert _refuses(model, {"גל": 1})


def test_a_property_name_starting_with_a_digit_of_any_script_gets_a_letter():
    model = build({"type": "object", "properties": {"٣a": {"type": "string"}}}, "Digit")
    assert model.model_validate({"٣a": "x"}).model_dump(by_alias=True) == {"٣a": "x"}
