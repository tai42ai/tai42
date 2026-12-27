"""Schema → ``TypedDict`` annotation tree.

Companion to the pydantic-model converter that emits a ``TypedDict`` for every
object node, so a value validated against the result round-trips to plain nested
``dict``s while still enforcing every representable constraint at every value
site. ``$ref`` resolves to the place it names; a recursive ``$ref`` (which a
``TypedDict`` tree cannot express) raises loudly rather than looping.
"""

from typing import Any, NotRequired, TypedDict, Union

from tai42_kit.utils.data.json_schema_util.constraints import _constrained, _literal, _map_json_type
from tai42_kit.utils.data.json_schema_util.object_shape import _keeps_own_properties, _merged_object
from tai42_kit.utils.data.json_schema_util.schema_places import _referenced_place


def json_schema_to_typed_dict(schema: dict[str, Any], name: str = "Response", *, max_depth: int = 50) -> Any:
    """Convert a JSON-Schema fragment into a ``TypedDict``-rooted annotation.

    A value validated against the result (via a pydantic ``TypeAdapter``, e.g.
    langchain's tool-calling structured-output path) round-trips to plain nested
    ``dict``s rather than model instances — preserving the dict shape a raw-schema
    ``response_format`` yields while still enforcing every representable constraint
    at every value site (object properties, array items/prefixItems,
    ``anyOf``/``oneOf`` members, ``additionalProperties`` map values), so an
    out-of-range integer (after ``inject_int64_bounds``) raises at parse rather
    than at serialization — wherever the integer sits.

    An object node is named by its ``title`` when present, so a union/``oneOf`` of
    titled variants fans out into tool specs whose names match the variant titles.
    ``$ref`` resolves to the place it names; a recursive ``$ref`` (which a ``TypedDict``
    tree cannot express) raises loudly rather than looping.
    """
    ctx: _TypedContext = {"root": schema, "built": {}, "building": set()}
    return _to_typed_annotation(schema, name, ctx, max_depth, 0)


class _TypedContext(TypedDict):
    root: dict[str, Any]
    # The annotation of each referenced place, and the places being built, by the identity of their node.
    built: dict[int, Any]
    building: set[int]


def _typed_from_type(schema: dict[str, Any], name: str, ctx: "_TypedContext", max_depth: int, depth: int) -> Any:
    """The ``type``-driven tail: list-union, object, array, scalar."""
    json_type = schema.get("type", "object")
    if isinstance(json_type, list):
        # Dynamic runtime Union over a tuple of types; PEP-604 `|` has no
        # dynamic-tuple form, so the typing.Union subscript is required here.
        return Union[  # noqa: UP007
            tuple(_typed_from_one_type(schema, member, name, ctx, max_depth, depth) for member in json_type)
        ]
    return _typed_from_one_type(schema, json_type, name, ctx, max_depth, depth)


def _typed_from_one_type(
    schema: dict[str, Any], json_type: str, name: str, ctx: "_TypedContext", max_depth: int, depth: int
) -> Any:
    """The annotation of the ``json_type`` values of ``schema``, with the constraints of that type."""
    if json_type == "object":
        return _typed_object(schema, name, ctx, max_depth, depth)
    if json_type == "array":
        return _constrained(_typed_array(schema, name, ctx, max_depth, depth), schema, json_type)
    return _constrained(_map_json_type(json_type), schema, json_type)


def _to_typed_annotation(
    schema: dict[str, Any] | bool, name: str, ctx: "_TypedContext", max_depth: int, depth: int
) -> Any:
    if depth > max_depth:
        raise ValueError(f"JSON schema nesting exceeds max_depth={max_depth} (at {name!r})")

    if schema is True:
        return Any
    if schema is False:
        raise ValueError(f"JSON schema false admits no value (at {name!r})")
    if "$ref" in schema:
        return _resolve_typed_ref(schema["$ref"], ctx, max_depth, depth)
    return _typed_from_structure(schema, name, ctx, max_depth, depth)


def _typed_from_structure(schema: dict[str, Any], name: str, ctx: "_TypedContext", max_depth: int, depth: int) -> Any:
    if _keeps_own_properties(schema):
        return _typed_from_type(schema, name, ctx, max_depth, depth)
    if "anyOf" in schema:
        return _typed_union(schema["anyOf"], name, "any", ctx, max_depth, depth)
    if "oneOf" in schema:
        return _typed_union(schema["oneOf"], name, "one", ctx, max_depth, depth)
    if "allOf" in schema:
        return _typed_allof(schema, name, ctx, max_depth, depth)
    if "const" in schema:
        return _literal([schema["const"]], schema)
    if "enum" in schema:
        return _literal(schema["enum"], schema)
    if "not" in schema or "type" not in schema:
        return Any

    return _typed_from_type(schema, name, ctx, max_depth, depth)


def _resolve_typed_ref(ref: str, ctx: "_TypedContext", max_depth: int, depth: int) -> Any:
    place = _referenced_place(ctx["root"], ref)
    if place is None:
        raise ValueError(f"JSON schema $ref {ref!r} has no matching place in the schema")
    key = id(place)
    if key in ctx["built"]:
        return ctx["built"][key]
    if key in ctx["building"]:
        raise ValueError(f"JSON schema $ref {ref!r} is recursive; a TypedDict tree cannot express a cycle")
    ctx["building"].add(key)
    built = _to_typed_annotation(place, ref.split("/")[-1], ctx, max_depth, depth + 1)
    ctx["building"].discard(key)
    ctx["built"][key] = built
    return built


def _typed_union(subschemas: list[Any], name: str, tag: str, ctx: "_TypedContext", max_depth: int, depth: int) -> Any:
    if not subschemas:
        raise ValueError(f"JSON schema union must contain at least one subschema (at {name!r})")
    members = [
        _to_typed_annotation(sub, f"{name}_{tag}{i}", ctx, max_depth, depth + 1) for i, sub in enumerate(subschemas)
    ]
    # Dynamic runtime Union over a tuple of types; PEP-604 `|` has no dynamic-tuple
    # form, so the typing.Union subscript is required here.
    return Union[tuple(members)]  # noqa: UP007


def _typed_allof(schema: dict[str, Any], name: str, ctx: "_TypedContext", max_depth: int, depth: int) -> Any:
    # allOf is an intersection; a TypedDict can express it only by the properties its members state.
    # Members that state none (e.g. scalar constraints) have no field form, so the whole node
    # falls back to Any — the structural ceiling the pydantic converter documents.
    if not _merged_object(ctx["root"], schema).properties:
        return Any
    return _typed_object(schema, name, ctx, max_depth, depth)


def _typed_object(schema: dict[str, Any], name: str, ctx: "_TypedContext", max_depth: int, depth: int) -> Any:
    title = schema.get("title") or name
    properties, required, known = _merged_object(ctx["root"], schema)
    if not known:
        # A TypedDict drops every key it does not name, those of the unknown member too.
        return Any
    additional = schema.get("additionalProperties", False)

    if additional and not properties:
        if isinstance(additional, dict):
            value_type = _to_typed_annotation(additional, f"{title}_Value", ctx, max_depth, depth + 1)
        else:
            value_type = Any
        return dict[str, value_type]

    fields: dict[str, Any] = {}
    for prop_name, prop_schema in properties.items():
        annotation = _to_typed_annotation(prop_schema, f"{title}_{prop_name}", ctx, max_depth, depth + 1)
        if prop_name not in required:
            annotation = NotRequired[annotation]
        fields[prop_name] = annotation

    # Dynamic functional TypedDict: the name and field map are built at runtime,
    # which the static form cannot express.
    return TypedDict(title, fields)  # pyright: ignore[reportArgumentType]


def _typed_array(schema: dict[str, Any], name: str, ctx: "_TypedContext", max_depth: int, depth: int) -> Any:
    item_schema = schema.get("items")
    if item_schema is True or item_schema == {}:
        return list[Any]
    variants: list[Any] = [
        _to_typed_annotation(sub, f"{name}_Item{i}", ctx, max_depth, depth + 1)
        for i, sub in enumerate(schema.get("prefixItems", []))
    ]
    if isinstance(item_schema, dict) and item_schema:
        variants.append(_to_typed_annotation(item_schema, f"{name}_Item", ctx, max_depth, depth + 1))
    if not variants:
        return list[Any]
    # Dynamic runtime Union over a tuple of types; PEP-604 `|` has no
    # dynamic-tuple form, so the typing.Union subscript is required here.
    return list[Union[tuple(variants)]]  # noqa: UP007
