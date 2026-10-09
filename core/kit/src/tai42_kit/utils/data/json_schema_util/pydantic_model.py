"""Schema → pydantic model tree.

Turns a JSON-Schema fragment (objects, arrays, refs, ``anyOf``/``allOf``/
``oneOf``, enums/consts, nullable unions) into a dynamically built pydantic model
or plain annotation. Value constraints ride along as ``Annotated`` metadata;
recursion is bounded by ``max_depth``.

Structural ceiling. A Python signature cannot express every JSON-Schema
construct: ``oneOf`` collapses to a plain ``Union`` (its exactly-one/XOR meaning
is lost), and ``not`` / conditional (``if``/``then``/``else``) subschemas fall
back to ``Any``. The faithful validator enforces those keywords directly.
"""

import builtins
import keyword
import re
from dataclasses import dataclass
from typing import Annotated, Any, ForwardRef, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, create_model
from pydantic.experimental.missing_sentinel import MISSING
from pydantic_core import ValidationError

from tai42_kit.utils.data.json_schema_util.constraints import _map_json_type, _value_constraint_metadata

reserved_words = set(keyword.kwlist) | set(dir(builtins))
# Pydantic BaseModel attributes/methods a field name must not shadow: a field named one of
# these warns (e.g. ``schema``) or raises (a protected ``model_`` method like ``model_dump``)
# at model creation, so the sanitizer suffixes such a name just as it does a keyword/builtin.
_basemodel_attrs = frozenset(dir(BaseModel))


@dataclass(frozen=True)
class _AuthoredDefault:
    """A property schema carrying an authored ``default``, and the type that default must validate against."""

    prop_schema: dict[str, Any]
    annotation: Any


def _refused_defaults(authored_defaults: list[_AuthoredDefault], namespace: dict[str, Any]) -> set[int]:
    """The ``id`` of each property schema whose authored ``default`` its own type refuses.

    Checked once every model of the conversion exists, so a property whose type refers to a
    model defined later (or to the model that holds it) resolves against ``namespace``.
    """
    refused: set[int] = set()
    for authored in authored_defaults:
        adapter: TypeAdapter[Any] = TypeAdapter(authored.annotation)
        adapter.rebuild(_types_namespace=namespace)
        try:
            adapter.validate_python(authored.prop_schema["default"])
        except ValidationError:
            refused.add(id(authored.prop_schema))
    return refused


def _without_refused_defaults(node: Any, refused: set[int]) -> Any:
    """A copy of the schema ``node`` with the ``default`` of every refused property schema left out."""
    if isinstance(node, dict):
        return {
            key: _without_refused_defaults(value, refused)
            for key, value in node.items()
            if not (key == "default" and id(node) in refused)
        }
    if isinstance(node, list):
        return [_without_refused_defaults(item, refused) for item in node]
    return node


def _handle_ref_schema(schema: dict[str, Any], parent_models: dict[str, type]) -> Any:
    ref_path = schema["$ref"].split("/")[-1]
    return parent_models.get(ref_path, ForwardRef(ref_path))


def _handle_anyof_schema(
    schema: dict[str, Any],
    model_name: str,
    parent_models: dict[str, type],
    max_depth: int,
    _depth: int,
    authored_defaults: list[_AuthoredDefault],
) -> Any:
    subschemas = schema["anyOf"]
    if not subschemas:
        raise ValueError(f"JSON schema 'anyOf' must contain at least one subschema (at {model_name!r})")
    # Dynamic runtime Union over a tuple of types; PEP-604 `|` has no
    # dynamic-tuple form, so the typing.Union subscript is required here.
    return Union[  # noqa: UP007
        tuple(
            _convert(s, f"{model_name}_any{i}", parent_models, max_depth, _depth + 1, authored_defaults)
            for i, s in enumerate(subschemas)
        )
    ]


def _handle_allof_schema(
    schema: dict[str, Any],
    model_name: str,
    parent_models: dict[str, type],
    max_depth: int,
    _depth: int,
    authored_defaults: list[_AuthoredDefault],
) -> Any:
    base_models = [
        _convert(s, f"{model_name}_all{i}", parent_models, max_depth, _depth + 1, authored_defaults)
        for i, s in enumerate(schema["allOf"])
    ]

    base_models = [m for m in base_models if isinstance(m, type) and issubclass(m, BaseModel)]
    if not base_models:
        return Any

    # A branch that refuses undeclared keys refuses them for the merged object too.
    forbids = any(m.model_config.get("extra") == "forbid" for m in base_models)
    config = ConfigDict(from_attributes=True, extra="forbid" if forbids else "allow", protected_namespaces=())
    model = create_model(
        schema.get("title") or model_name,
        __base__=tuple(base_models),
        __module__="pydantic_generated",
        __config__=config,
    )

    model.__doc__ = schema.get("description", "")
    return model


def _handle_oneof_schema(
    schema: dict[str, Any],
    model_name: str,
    parent_models: dict[str, type],
    max_depth: int,
    _depth: int,
    authored_defaults: list[_AuthoredDefault],
) -> Any:
    subschemas = schema["oneOf"]
    if not subschemas:
        raise ValueError(f"JSON schema 'oneOf' must contain at least one subschema (at {model_name!r})")
    # Dynamic runtime Union over a tuple of types; PEP-604 `|` has no
    # dynamic-tuple form, so the typing.Union subscript is required here.
    return Union[  # noqa: UP007
        tuple(
            _convert(s, f"{model_name}_one{i}", parent_models, max_depth, _depth + 1, authored_defaults)
            for i, s in enumerate(subschemas)
        )
    ]


def _handle_const_schema(schema: dict[str, Any]) -> Any:
    return Literal[schema["const"]]


def _handle_enum_schema(schema: dict[str, Any]) -> Any:
    return Literal[tuple(schema["enum"])]


def _handle_nullable_type_schema(
    schema: dict[str, Any],
    model_name: str,
    parent_models: dict[str, type],
    is_top_level: bool,
    max_depth: int,
    _depth: int,
    authored_defaults: list[_AuthoredDefault],
) -> Any:
    json_types = schema["type"]

    non_null_types = [t for t in json_types if t != "null"]

    if len(non_null_types) == 1:
        single_type = non_null_types[0]

        if single_type == "object":
            return (
                _handle_object_schema(
                    schema, model_name, parent_models, is_top_level, max_depth, _depth, authored_defaults
                )
                | None
            )

        if single_type == "array":
            return _handle_array_schema(schema, model_name, parent_models, max_depth, _depth, authored_defaults) | None

        return _map_json_type(single_type) | None

    # Dynamic runtime Union over a tuple of types; PEP-604 `|` has no
    # dynamic-tuple form, so the typing.Union subscript is required here.
    inner_union = Union[tuple(_map_json_type(t) for t in non_null_types)]  # noqa: UP007
    return inner_union | None


def _sanitize_field_name(prop_name: str) -> str:
    """Return a pydantic-legal field name for a JSON property key.

    Strips a leading ``$``, rewrites ``-``/``@``/non-alnum runs, letter-prefixes a digit/underscore
    start, and suffixes a reserved word so it never shadows a builtin, a keyword, or a pydantic
    ``BaseModel`` attribute/method (e.g. ``schema``, ``model_dump``) — the latter two would otherwise
    warn or raise at model creation. The original JSON key is kept as the field's alias, so the
    sanitized name round-trips back to it.
    """
    sanitized_name = prop_name
    sanitized_name = sanitized_name.removeprefix("$")
    sanitized_name = re.sub(r"^-", "neg_", sanitized_name)
    sanitized_name = re.sub(r"[@]", "at_", sanitized_name)
    sanitized_name = re.sub(r"[^a-zA-Z0-9_]", "_", sanitized_name)
    # Pydantic forbids field names that start with a digit or underscore, so
    # prefix those with a letter; the alias keeps the original JSON key.
    if sanitized_name and (sanitized_name[0].isdigit() or sanitized_name[0] == "_"):
        sanitized_name = "field_" + sanitized_name
    while sanitized_name in reserved_words or sanitized_name in _basemodel_attrs or keyword.iskeyword(sanitized_name):
        sanitized_name += "_"
    return sanitized_name


def _object_extra_policy(schema: dict[str, Any]) -> Literal["allow", "forbid"]:
    """The pydantic ``extra`` policy an object schema's ``additionalProperties`` implies.

    ``false`` refuses an undeclared key; anything else keeps it, an absent keyword
    included (JSON Schema's default). Passed into ``create_model``: pydantic reads
    ``extra`` only at class creation.
    """
    return "forbid" if schema.get("additionalProperties") is False else "allow"


def _extra_value_type(
    additional_props: Any,
    model_name: str,
    parent_models: dict[str, type],
    max_depth: int,
    depth: int,
    authored_defaults: list[_AuthoredDefault],
) -> Any:
    """The type an undeclared key's value must have: ``additionalProperties`` when it is a schema, else ``Any``."""
    if not isinstance(additional_props, dict):
        return Any
    return _convert(additional_props, f"{model_name}_Value", parent_models, max_depth, depth + 1, authored_defaults)


def _build_property_field(
    prop_name: str,
    prop_schema: dict[str, Any],
    required: set[str],
    model_name: str,
    parent_models: dict[str, type],
    max_depth: int,
    depth: int,
    authored_defaults: list[_AuthoredDefault],
) -> tuple[Any, Any]:
    """Build one property's ``(annotation, Field)`` pair.

    The recursed model carries its value constraints and, for a property the author
    typed as nullable, its ``| None``. A property absent from ``required`` may be
    OMITTED, which is not the same as nullable: without an authored ``default`` it
    defaults to the ``MISSING`` sentinel, which every dump leaves out and the JSON
    schema does not show, and its type stays the authored one, so an explicit null is
    accepted only where that type admits null. An authored ``default`` is the field's
    default and is recorded in ``authored_defaults``, where the conversion checks it
    against the property's type once every model exists. The alias keeps the original
    JSON key when the field name was sanitized.
    """
    prop_model: Any = _convert(
        prop_schema, f"{model_name}_{prop_name}", parent_models, max_depth, depth + 1, authored_defaults
    )

    # Carry the schema's value constraints as Annotated metadata on the property
    # annotation, so they survive into the re-derived schema and the coercion validator.
    metadata = _value_constraint_metadata(prop_schema)
    if metadata:
        prop_model = Annotated[prop_model, *metadata]

    if prop_name in required:
        default = ...
    elif "default" in prop_schema:
        default = prop_schema["default"]
        authored_defaults.append(_AuthoredDefault(prop_schema, prop_model))
    else:
        default = MISSING

    sanitized_name = _sanitize_field_name(prop_name)
    alias = prop_name if sanitized_name != prop_name else None

    # ``format`` has no validation semantics — carry it as json_schema_extra
    # so it survives into the re-derived schema.
    fmt = prop_schema.get("format")
    json_schema_extra = {"format": fmt} if fmt is not None else None

    return (
        prop_model,
        Field(
            default=default,
            title=prop_schema.get("title"),
            description=prop_schema.get("description"),
            alias=alias,
            json_schema_extra=json_schema_extra,
        ),
    )


def _handle_object_schema(
    schema: dict[str, Any],
    model_name: str,
    parent_models: dict[str, type],
    is_top_level: bool,
    max_depth: int,
    _depth: int,
    authored_defaults: list[_AuthoredDefault],
) -> Any:
    additional_props = schema.get("additionalProperties")
    has_additional = "additionalProperties" in schema
    properties = schema.get("properties", {})
    extra_policy = _object_extra_policy(schema)

    if has_additional and extra_policy == "allow" and not properties:
        return dict[
            str, _extra_value_type(additional_props, model_name, parent_models, max_depth, _depth, authored_defaults)
        ]

    fields: dict[str, Any] = {}
    if isinstance(additional_props, dict):
        # A typed ``__pydantic_extra__`` validates every undeclared key's value by the schema.
        fields["__pydantic_extra__"] = (
            dict[
                str,
                _extra_value_type(additional_props, model_name, parent_models, max_depth, _depth, authored_defaults),
            ],
            None,
        )
    sanitized_origins: dict[str, str] = {}
    required = set(schema.get("required", []))
    for prop_name, prop_schema in properties.items():
        sanitized_name = _sanitize_field_name(prop_name)
        # Distinct properties may sanitize to the same python field name (e.g.
        # "a-b" and "a_b" both become "a_b"), which would overwrite one field and
        # silently drop the other; refuse the schema instead.
        if sanitized_name in sanitized_origins:
            raise ValueError(
                f"properties {sanitized_origins[sanitized_name]!r} and {prop_name!r} "
                f"both sanitize to field name {sanitized_name!r}"
            )
        sanitized_origins[sanitized_name] = prop_name
        fields[sanitized_name] = _build_property_field(
            prop_name, prop_schema, required, model_name, parent_models, max_depth, _depth, authored_defaults
        )

    # An object node is named by its ``title`` when present (falling back to the
    # positional model name), so a union/``oneOf`` of titled variants binds to tool specs
    # whose names match the variant titles — mirroring the TypedDict converter.
    # ``protected_namespaces=()`` so a property sanitized into the ``model_`` namespace
    # (e.g. ``model_dump`` -> ``model_dump_``) builds without a spurious namespace warning.
    config = ConfigDict(
        from_attributes=True,
        extra=extra_policy,
        protected_namespaces=(),
    )
    model = create_model(
        schema.get("title") or model_name,
        __base__=BaseModel,
        __module__="pydantic_generated",
        __config__=config,
        **fields,
    )

    if is_top_level:
        types_namespace = dict(parent_models)
        types_namespace[model_name] = model
        for v in parent_models.values():
            if isinstance(v, type) and issubclass(v, BaseModel):
                v.model_rebuild(_types_namespace=types_namespace)
        model.model_rebuild(_types_namespace=types_namespace)

    model.__doc__ = schema.get("description", "")
    return model


def _handle_array_schema(
    schema: dict[str, Any],
    model_name: str,
    parent_models: dict[str, type],
    max_depth: int,
    _depth: int,
    authored_defaults: list[_AuthoredDefault],
) -> Any:
    item_schema = schema.get("items", {})
    if not item_schema:
        return list[Any]

    item_model = _convert(item_schema, f"{model_name}_Item", parent_models, max_depth, _depth + 1, authored_defaults)

    # Array items own a value site too: carry the item schema's constraints as
    # Annotated metadata on the element type (``list[Annotated[T, ...]]``) so an
    # item constraint (e.g. an item ``pattern`` or ``minLength``) is enforced and
    # re-emitted, mirroring the per-property carry in ``_handle_object_schema``.
    metadata = _value_constraint_metadata(item_schema)
    if metadata:
        item_model = Annotated[item_model, *metadata]
    return list[item_model]


def _register_defs(
    schema: dict[str, Any],
    parent_models: dict[str, type],
    max_depth: int,
    depth: int,
    authored_defaults: list[_AuthoredDefault],
) -> None:
    """Build and register each ``$defs`` entry into ``parent_models`` (once each).

    A schema with no ``$defs`` registers nothing.
    """
    for def_name, def_schema in schema.get("$defs", {}).items():
        if def_name not in parent_models:
            parent_models[def_name] = _convert(
                def_schema, def_name, parent_models, max_depth, depth + 1, authored_defaults
            )


def _pydantic_from_type(
    schema: dict[str, Any],
    model_name: str,
    parent_models: dict[str, type],
    is_top_level: bool,
    max_depth: int,
    depth: int,
    authored_defaults: list[_AuthoredDefault],
) -> Any:
    """The ``type``-driven tail: nullable/list-union, object, array, scalar."""
    json_type = schema["type"]

    if isinstance(json_type, list):
        if "null" in json_type:
            return _handle_nullable_type_schema(
                schema, model_name, parent_models, is_top_level, max_depth, depth, authored_defaults
            )
        # Dynamic runtime Union over a tuple of types; PEP-604 `|` has no
        # dynamic-tuple form, so the typing.Union subscript is required here.
        return Union[tuple(_map_json_type(t) for t in json_type if t != "null")]  # noqa: UP007

    if json_type == "object":
        return _handle_object_schema(
            schema, model_name, parent_models, is_top_level, max_depth, depth, authored_defaults
        )

    if json_type == "array":
        return _handle_array_schema(schema, model_name, parent_models, max_depth, depth, authored_defaults)

    return _map_json_type(json_type)


def _convert(
    schema: dict[str, Any],
    model_name: str,
    parent_models: dict[str, type],
    max_depth: int,
    depth: int,
    authored_defaults: list[_AuthoredDefault],
    *,
    is_top_level: bool = False,
) -> Any:
    """Convert one schema node, registering its ``$defs`` and recording its authored defaults."""
    if depth > max_depth:
        raise ValueError(f"JSON schema nesting exceeds max_depth={max_depth} (at {model_name!r})")

    _register_defs(schema, parent_models, max_depth, depth, authored_defaults)

    if "$ref" in schema:
        return _handle_ref_schema(schema, parent_models)

    if "anyOf" in schema:
        return _handle_anyof_schema(schema, model_name, parent_models, max_depth, depth, authored_defaults)

    if "allOf" in schema:
        return _handle_allof_schema(schema, model_name, parent_models, max_depth, depth, authored_defaults)

    if "oneOf" in schema:
        return _handle_oneof_schema(schema, model_name, parent_models, max_depth, depth, authored_defaults)

    if "const" in schema:
        return _handle_const_schema(schema)

    if "enum" in schema:
        return _handle_enum_schema(schema)

    if "not" in schema:
        # Fallback to Any, as Pydantic doesn't support direct "not" constraints
        return Any

    if "type" not in schema:
        return Any

    return _pydantic_from_type(schema, model_name, parent_models, is_top_level, max_depth, depth, authored_defaults)


def json_schema_to_pydantic_model(
    schema: dict[str, Any],
    model_name: str = "RootModel",
    parent_models: dict[str, type] | None = None,
    *,
    max_depth: int = 50,
    _depth: int = 0,
) -> Any:
    """Convert a JSON Schema into a pydantic model class (or the type annotation for a non-object schema).

    An object node is named by its ``title`` when present, falling back to ``model_name``;
    ``max_depth`` bounds nesting and raises when exceeded. An authored ``default`` becomes its
    field's default only where the property's own type accepts it; a default the type refuses
    (``null`` on a ``string``) leaves the property optional with no default, so it is neither
    advertised nor filled in.
    """
    is_top_level = parent_models is None
    models: dict[str, type] = {} if parent_models is None else parent_models
    given_models = dict(models)
    authored_defaults: list[_AuthoredDefault] = []
    converted = _convert(schema, model_name, models, max_depth, _depth, authored_defaults, is_top_level=is_top_level)
    namespace = {**models, model_name: converted}
    if isinstance(converted, type):
        # A root object named by its ``title`` is referred to by that name.
        namespace[converted.__name__] = converted
    refused = _refused_defaults(authored_defaults, namespace)
    if not refused:
        return converted
    # The models built above carry the refused defaults: build the tree again without them.
    models.clear()
    models.update(given_models)
    return _convert(
        _without_refused_defaults(schema, refused), model_name, models, max_depth, _depth, [], is_top_level=is_top_level
    )
