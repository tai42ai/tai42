"""Schema → pydantic model tree.

Turns a JSON-Schema fragment (objects, arrays, refs, ``anyOf``/``allOf``/
``oneOf``, enums/consts, nullable unions) into a dynamically built pydantic model
or plain annotation. Value constraints and the mark of a secret ride along as
``Annotated`` metadata; recursion is bounded by ``max_depth``.

Structural ceiling. A Python signature cannot express every JSON-Schema
construct: ``oneOf`` collapses to a plain ``Union`` (its exactly-one/XOR meaning
is lost), and ``not`` / conditional (``if``/``then``/``else``) subschemas fall
back to ``Any``. The faithful validator enforces those keywords directly. A type
that stands for schemas it cannot express is marked a secret where one of them marks one.
"""

import builtins
import keyword
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from types import SimpleNamespace
from typing import Annotated, Any, ForwardRef, Literal, TypeAliasType, Union, get_args, get_origin, get_type_hints

from pydantic import MISSING, BaseModel, ConfigDict, Field, TypeAdapter, create_model
from pydantic.fields import FieldInfo
from pydantic_core import ValidationError
from tai42_contract.secrets import SECRET_MARK

from tai42_kit.utils.data.argument_schema import ArgumentSchema, secret_mark
from tai42_kit.utils.data.json_schema_util.constraints import (
    _constrained,
    _literal,
    _map_json_type,
    _pattern_constraint,
)
from tai42_kit.utils.data.json_schema_util.object_shape import (
    _keeps_own_properties,
    _merged_object,
    _properties_with_alternatives,
)
from tai42_kit.utils.data.json_schema_util.schema_places import iter_schema_nodes, referenced_place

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


@dataclass
class _Conversion:
    """The state of one conversion; a place of the schema is known by the identity of its node."""

    root: dict[str, Any]
    root_name: str
    given_models: dict[str, type]
    max_depth: int
    authored_defaults: list[_AuthoredDefault] = field(default_factory=list)
    # Every model made, in order.
    models: list[type[BaseModel]] = field(default_factory=list)
    # The type of each converted place, held with its node so that no other node takes its identity.
    types: dict[int, tuple[Any, Any]] = field(default_factory=dict)
    building: set[int] = field(default_factory=set)
    # The places whose fields are being read for a type that extends them.
    extended: set[int] = field(default_factory=set)
    # The referenced places, each with its name, in the order they were met.
    referenced: list[tuple[dict[str, Any], str]] = field(default_factory=list)
    # The name each place was referred to by before it was converted.
    forward_names: dict[int, str] = field(default_factory=dict)
    # The type of each of those names, once every place is converted.
    namespace: dict[str, Any] = field(default_factory=dict)

    @cached_property
    def _reader(self) -> ArgumentSchema:
        return ArgumentSchema(self.root)

    def standing_for(self, annotation: Any, schemas: Iterable[Any]) -> Any:
        """``annotation`` for values of ``schemas`` it does not express: a secret where one marks any place."""
        marks = any(self._reader.marks_a_secret(self._reader.at(schema)) for schema in schemas)
        return _marked(annotation, SECRET_MARK if marks else {})

    def place(self, ref: str) -> Any:
        """The schema ``ref`` names, the root by its model's name included, or ``None``."""
        place = referenced_place(self.root, ref)
        return self.root if place is None and ref.split("/")[-1] == self.root_name else place

    def forward_reference(self, place: dict[str, Any], name: str) -> ForwardRef:
        """A reference to a place not converted yet; :attr:`namespace` resolves it once it is."""
        self.referenced.append((place, name))
        return ForwardRef(self.forward_names.setdefault(id(place), f"place_{len(self.forward_names)}"))

    def resolve_forward_names(self) -> None:
        """Give every forward name its type, and one that holds itself a type of its own name.

        A model may refer to itself; a union, list or map that does has no end when written out.
        """
        types = {name: self.types[key][1] for key, name in self.forward_names.items()}
        titles = {
            self.forward_names[id(place)]: place.get("title") or (self.root_name if place is self.root else name)
            for place, name in reversed(self.referenced)
        }
        links = {name: _forward_names_in(converted) for name, converted in types.items()}
        for name, converted in types.items():
            holds_itself = name in _reached(name, links)
            self.namespace[name] = self._recursive_type(titles[name], converted) if holds_itself else converted

    def _recursive_type(self, title: str, converted: Any) -> TypeAliasType:
        # Only a ``type`` statement is read late, when every name has its type, and only the call takes a title.
        type Written = self.resolved(converted)  # pyright: ignore[reportGeneralTypeIssues, reportInvalidTypeForm]
        return TypeAliasType(title, Written)  # pyright: ignore[reportGeneralTypeIssues]

    def resolved(self, converted: Any) -> Any:
        holder = SimpleNamespace(__annotations__={"converted": converted})
        return get_type_hints(holder, localns=self.namespace, include_extras=True)["converted"]

    def finish(self, converted: Any) -> Any:
        """``converted`` with every forward reference resolved, in the models made too.

        A reader of an annotation has no way to the conversion's names, so a model's raw annotations
        are resolved as well.
        """
        if not self.forward_names:
            return converted
        self.resolve_forward_names()
        for model in self.models:
            model.model_rebuild(_types_namespace=self.namespace)
        for model in self.models:
            hints = get_type_hints(model, localns=self.namespace, include_extras=True)
            model.__annotations__ = {name: hints[name] for name in model.__annotations__}
        return self.resolved(converted)


def _marked(annotation: Any, mark: Mapping[str, Any]) -> Any:
    """``annotation`` with the keywords of ``mark`` in the JSON schema of its values."""
    return Annotated[annotation, Field(json_schema_extra=dict(mark))] if mark else annotation


def _forward_names_in(annotation: Any) -> set[str]:
    """The names an annotation refers to when written out; a model is not written out, so its fields' are not."""
    if isinstance(annotation, ForwardRef):
        return {annotation.__forward_arg__}
    return {name for part in get_args(annotation) for name in _forward_names_in(part)}


def _reached(name: str, links: dict[str, set[str]]) -> set[str]:
    """Every name reached from ``name`` over one or more ``links``."""
    reached: set[str] = set()
    pending = [name]
    while pending:
        new = links.get(pending.pop(), set()) - reached
        reached |= new
        pending.extend(new)
    return reached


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


def _handle_ref_schema(schema: dict[str, Any], conversion: _Conversion) -> Any:
    ref = schema["$ref"]
    name = ref.split("/")[-1]
    if name in conversion.given_models:
        return conversion.given_models[name]
    place = conversion.place(ref)
    if place is None:
        return ForwardRef("unresolved_" + re.sub(r"\W", "_", ref))
    if isinstance(place, dict) and id(place) not in conversion.types:
        return conversion.forward_reference(place, name)
    return _convert_place(place, name, conversion)


def _convert_place(place: Any, name: str, conversion: _Conversion) -> Any:
    """The type of a referenced place: at a depth of its own, since only nesting counts against the bound."""
    return _convert(place, conversion.root_name if place is conversion.root else name, conversion, 1)


def _convert_referenced_places(conversion: _Conversion) -> None:
    """Convert every place the schema refers to but the root, one after another.

    A reference met before its place is converted is a forward one, so a long chain of
    definitions nests no deeper than one of them. Places are taken in document order: definitions
    that list the referred part first give finished models all along.
    """
    nodes = [node for node, _ in iter_schema_nodes(conversion.root)]
    for node in nodes:
        if "$ref" in node:
            _handle_ref_schema(node, conversion)
    position = {id(node): index for index, node in enumerate(nodes)}
    conversion.referenced.sort(key=lambda reference: position.get(id(reference[0]), len(nodes)))
    # The list grows while it is walked: a converted place names further ones.
    for place, name in conversion.referenced:
        if place is not conversion.root:
            _convert_place(place, name, conversion)


def _handle_union_schema(
    keyword: str, schema: dict[str, Any], model_name: str, conversion: _Conversion, depth: int
) -> Any:
    subschemas = schema[keyword]
    if not subschemas:
        raise ValueError(f"JSON schema {keyword!r} must contain at least one subschema (at {model_name!r})")
    # Dynamic runtime Union over a tuple of types; PEP-604 `|` has no
    # dynamic-tuple form, so the typing.Union subscript is required here.
    return Union[  # noqa: UP007
        tuple(_convert(s, f"{model_name}_{keyword[:3]}{i}", conversion, depth + 1) for i, s in enumerate(subschemas))
    ]


def _base_type(schema: Any, model_name: str, conversion: _Conversion, depth: int) -> Any:
    """The type of one ``allOf`` member, whose fields the extending type takes.

    A class can extend only a finished one, so a referenced base is converted at once, and one that
    is being converted (it holds the type extending it) once more, for its fields alone.
    """
    if not isinstance(schema, dict) or "$ref" not in schema:
        return _convert(schema, model_name, conversion, depth + 1)
    name = schema["$ref"].split("/")[-1]
    if name in conversion.given_models:
        return conversion.given_models[name]
    place = conversion.place(schema["$ref"])
    if not isinstance(place, dict) or id(place) in conversion.extended:
        return Any
    if "$ref" not in place and id(place) not in conversion.building:
        return _convert_place(place, name, conversion)
    conversion.extended.add(id(place))
    if "$ref" in place:
        base = _base_type(place, model_name, conversion, depth)
    else:
        base = _convert_node(place, model_name, conversion, depth + 1)
    conversion.extended.discard(id(place))
    return base


def _handle_allof_schema(
    schema: dict[str, Any], model_name: str, conversion: _Conversion, depth: int, own: type[BaseModel] | None = None
) -> Any:
    """One model with the fields of every ``allOf`` member, and of the ``own`` model of the properties beside it."""
    members = [_base_type(s, f"{model_name}_all{i}", conversion, depth) for i, s in enumerate(schema["allOf"])]
    base_models: list[type[BaseModel]] = []
    # What a member that is no plain model says of the value has no field to stand in.
    unexpressed = [s for s, member in zip(schema["allOf"], members, strict=True) if not isinstance(member, type)]
    for member in (own, *(get_args(member)[0] if get_origin(member) is Annotated else member for member in members)):
        # A class listed beside one that extends it adds nothing and has no place in the bases' order.
        if (
            isinstance(member, type)
            and issubclass(member, BaseModel)
            and not any(issubclass(base, member) for base in base_models)
        ):
            base_models = [base for base in base_models if not issubclass(member, base)] + [member]
    if not base_models:
        return conversion.standing_for(Any, schema["allOf"])

    # A branch that refuses undeclared keys refuses them for the merged object too.
    forbids = any(m.model_config.get("extra") == "forbid" for m in base_models)
    fields = _fields_required_beside(base_models, _merged_object(conversion.root, schema).required)
    model = _make_model(schema, model_name, conversion, "forbid" if forbids else "allow", tuple(base_models), fields)
    return conversion.standing_for(model, unexpressed)


def _fields_required_beside(base_models: list[type[BaseModel]], required: set[str]) -> dict[str, Any]:
    """The fields the models leave optional and the object extending them requires, as required ones."""
    inherited: dict[str, FieldInfo] = {}
    for model in base_models:
        inherited = {**model.model_fields, **inherited}
    return {
        name: (
            info.rebuild_annotation(),
            Field(
                default=...,
                title=info.title,
                description=info.description,
                alias=info.alias,
                json_schema_extra=info.json_schema_extra,
            ),
        )
        for name, info in inherited.items()
        if (info.alias or name) in required and not info.is_required()
    }


def _handle_const_schema(schema: dict[str, Any]) -> Any:
    return _literal([schema["const"]], schema)


def _handle_enum_schema(schema: dict[str, Any]) -> Any:
    return _literal(schema["enum"], schema)


def _sanitize_field_name(prop_name: str) -> str:
    """Return a pydantic-legal field name for a JSON property key.

    Strips a leading ``$``, rewrites ``-``/``@`` and every character no Python name takes,
    letter-prefixes a start that is no letter, and suffixes a reserved word so it never shadows a
    builtin, a keyword, or a pydantic ``BaseModel`` attribute/method (e.g. ``schema``,
    ``model_dump``) — the latter two would otherwise warn or raise at model creation. The original
    JSON key is kept as the field's alias, so the sanitized name round-trips back to it.
    """
    sanitized_name = prop_name
    sanitized_name = sanitized_name.removeprefix("$")
    sanitized_name = re.sub(r"^-", "neg_", sanitized_name)
    sanitized_name = re.sub(r"[@]", "at_", sanitized_name)
    sanitized_name = "".join(char if f"_{char}".isidentifier() else "_" for char in sanitized_name)
    # A name starts with a letter, and pydantic forbids a leading underscore, so
    # prefix any other start; the alias keeps the original JSON key.
    if sanitized_name and (sanitized_name[0] == "_" or not sanitized_name[0].isidentifier()):
        sanitized_name = "field_" + sanitized_name
    while sanitized_name in reserved_words or sanitized_name in _basemodel_attrs or keyword.iskeyword(sanitized_name):
        sanitized_name += "_"
    return sanitized_name


def _undeclared_keys(schema: dict[str, Any], model_name: str, conversion: _Conversion, depth: int) -> Any:
    """The ``dict`` type of an object's undeclared keys, or ``None`` where it refuses them all.

    ``additionalProperties`` of ``false`` refuses every key but one that matches a declared
    pattern, whose value may be of the type of any of the patterns; a schema types every
    undeclared value; anything else takes any, an absent keyword included (JSON Schema's default).
    """
    additional = schema.get("additionalProperties")
    # A pattern whose schema is ``false`` declares no key.
    patterns = {pattern: s for pattern, s in schema.get("patternProperties", {}).items() if s is not False}
    if additional is not False:
        value: Any = Any
        if isinstance(additional, dict):
            value = _convert(additional, f"{model_name}_Value", conversion, depth + 1)
        return dict[str, conversion.standing_for(value, patterns.values())]
    if not patterns:
        return None
    # Dynamic runtime Unions over a tuple of types; PEP-604 `|` has no
    # dynamic-tuple form, so the typing.Union subscript is required here.
    key_type = Union[tuple(Annotated[str, _pattern_constraint(pattern)] for pattern in patterns)]  # noqa: UP007
    value_type = Union[  # noqa: UP007
        tuple(_convert(s, f"{model_name}_Value{i}", conversion, depth + 1) for i, s in enumerate(patterns.values()))
    ]
    return dict[key_type, value_type]


def _make_model(
    schema: dict[str, Any],
    model_name: str,
    conversion: _Conversion,
    extra: Literal["allow", "forbid"],
    bases: tuple[type[BaseModel], ...],
    fields: dict[str, Any],
) -> type[BaseModel]:
    """The model of an object node, named by its ``title`` when present.

    A union/``oneOf`` of titled variants thus binds to tool specs whose names match the variant
    titles — mirroring the TypedDict converter. ``extra`` is passed into ``create_model``: pydantic
    reads it only at class creation. ``protected_namespaces=()`` so a property sanitized into the
    ``model_`` namespace (e.g. ``model_dump`` -> ``model_dump_``) builds without a spurious warning.
    """
    model = create_model(
        schema.get("title") or model_name,
        __base__=bases,
        __module__="pydantic_generated",
        __config__=ConfigDict(from_attributes=True, extra=extra, protected_namespaces=()),
        **fields,
    )
    model.__doc__ = schema.get("description", "")
    conversion.models.append(model)
    return model


def _build_property_field(
    prop_name: str,
    prop_schema: dict[str, Any] | bool,
    required: set[str],
    model_name: str,
    conversion: _Conversion,
    depth: int,
) -> tuple[Any, Any]:
    """Build one property's ``(annotation, Field)`` pair.

    The recursed model carries its value constraints and, for a property the author
    typed as nullable, its ``| None``. A property absent from ``required`` may be
    OMITTED, which is not the same as nullable: without an authored ``default`` it
    defaults to the ``MISSING`` sentinel, which every dump leaves out and the JSON
    schema does not show, and its type stays the authored one, so an explicit null is
    accepted only where that type admits null. An authored ``default`` is the field's
    default and is recorded in the conversion's ``authored_defaults``, where the conversion checks it
    against the property's type once every model exists. The alias keeps the original
    JSON key when the field name was sanitized.
    """
    prop_model: Any = _convert(prop_schema, f"{model_name}_{prop_name}", conversion, depth + 1)
    if isinstance(prop_schema, bool):
        prop_schema = {}

    if prop_name in required:
        default = ...
    elif "default" in prop_schema:
        default = prop_schema["default"]
        conversion.authored_defaults.append(_AuthoredDefault(prop_schema, prop_model))
    else:
        default = MISSING

    sanitized_name = _sanitize_field_name(prop_name)
    alias = prop_name if sanitized_name != prop_name else None

    # ``format`` has no validation semantics — carry it as json_schema_extra
    # so it survives into the re-derived schema. A field given none keeps that of its type.
    fmt = prop_schema.get("format")
    carried: dict[str, Any] = {"json_schema_extra": {"format": fmt}} if fmt is not None else {}

    return (
        prop_model,
        Field(
            default=default,
            title=prop_schema.get("title"),
            description=prop_schema.get("description"),
            alias=alias,
            **carried,
        ),
    )


def _handle_object_schema(schema: dict[str, Any], model_name: str, conversion: _Conversion, depth: int) -> Any:
    """The type of an object node: a model, or a ``dict`` for one that declares only its undeclared keys.

    Properties beside a combinator are the model's own: the members of an ``allOf`` are extended,
    and those of an ``anyOf``/``oneOf`` add theirs as optional ones.
    """
    properties = _properties_with_alternatives(conversion.root, schema)
    undeclared = _undeclared_keys(schema, model_name, conversion, depth)
    if undeclared is not None and "additionalProperties" in schema and not properties:
        return undeclared

    fields: dict[str, Any] = {}
    if undeclared not in (None, dict[str, Any]):
        # A typed ``__pydantic_extra__`` validates every undeclared key and its value.
        fields["__pydantic_extra__"] = (undeclared, None)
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
        fields[sanitized_name] = _build_property_field(prop_name, prop_schema, required, model_name, conversion, depth)

    model = _make_model(
        schema, model_name, conversion, "forbid" if undeclared is None else "allow", (BaseModel,), fields
    )
    if "allOf" in schema:
        return _handle_allof_schema(schema, model_name, conversion, depth, own=model)
    return model


def _handle_array_schema(schema: dict[str, Any], model_name: str, conversion: _Conversion, depth: int) -> Any:
    item_schema = schema.get("items")
    places = schema.get("prefixItems", [])
    if not isinstance(item_schema, dict) or not item_schema:
        by_place = item_schema if isinstance(item_schema, list) else []
        return list[conversion.standing_for(Any, (*places, *by_place))]
    # A signature cannot say which type stands at which place, so an element may be of the type of any.
    # Dynamic runtime Union over a tuple of types; PEP-604 `|` has no
    # dynamic-tuple form, so the typing.Union subscript is required here.
    element = Union[
        (
            *(_convert(s, f"{model_name}_Item{i}", conversion, depth + 1) for i, s in enumerate(places)),
            _convert(item_schema, f"{model_name}_Item", conversion, depth + 1),
        )
    ]
    return list[element]


def _pydantic_from_type(
    schema: dict[str, Any], json_type: str | list[str], model_name: str, conversion: _Conversion, depth: int
) -> Any:
    """The type of the ``json_type`` values of ``schema``, with the constraints of that type.

    Each type of a list is converted as it would be alone.
    """
    if isinstance(json_type, list):
        # Dynamic runtime Union over a tuple of types; PEP-604 `|` has no
        # dynamic-tuple form, so the typing.Union subscript is required here.
        return Union[  # noqa: UP007
            tuple(_pydantic_from_type(schema, member, model_name, conversion, depth) for member in json_type)
        ]
    if json_type == "object":
        return _handle_object_schema(schema, model_name, conversion, depth)
    if json_type == "array":
        return _constrained(_handle_array_schema(schema, model_name, conversion, depth), schema, json_type)
    return _constrained(_map_json_type(json_type), schema, json_type)


def _convert(schema: dict[str, Any] | bool, model_name: str, conversion: _Conversion, depth: int) -> Any:
    """The type of one place of the schema, converted once however often it is referred to."""
    if schema is True:
        return Any
    if schema is False:
        raise ValueError(f"JSON schema false admits no value (at {model_name!r})")
    key = id(schema)
    if key in conversion.types:
        return conversion.types[key][1]
    outermost = key not in conversion.building
    conversion.building.add(key)
    converted = _marked(_convert_node(schema, model_name, conversion, depth), secret_mark(schema))
    if outermost:
        conversion.building.discard(key)
    conversion.types[key] = (schema, converted)
    return converted


def _convert_node(schema: dict[str, Any], model_name: str, conversion: _Conversion, depth: int) -> Any:
    if depth > conversion.max_depth:
        raise ValueError(f"JSON schema nesting exceeds max_depth={conversion.max_depth} (at {model_name!r})")

    if "$ref" in schema:
        return _handle_ref_schema(schema, conversion)

    if _keeps_own_properties(schema):
        return _pydantic_from_type(schema, schema.get("type", "object"), model_name, conversion, depth)

    if "anyOf" in schema:
        return _handle_union_schema("anyOf", schema, model_name, conversion, depth)

    if "allOf" in schema:
        return _handle_allof_schema(schema, model_name, conversion, depth)

    if "oneOf" in schema:
        return _handle_union_schema("oneOf", schema, model_name, conversion, depth)

    if "const" in schema:
        return _handle_const_schema(schema)

    if "enum" in schema:
        return _handle_enum_schema(schema)

    if "not" in schema or "type" not in schema:
        # Pydantic has no direct "not" constraint, so a negated node takes any value like an untyped one.
        return Any

    return _pydantic_from_type(schema, schema["type"], model_name, conversion, depth)


def _convert_root(conversion: _Conversion, depth: int) -> Any:
    _convert_referenced_places(conversion)
    return conversion.finish(_convert(conversion.root, conversion.root_name, conversion, depth))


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
    given_models = parent_models or {}
    conversion = _Conversion(schema, model_name, given_models, max_depth)
    converted = _convert_root(conversion, _depth)
    refused = _refused_defaults(conversion.authored_defaults, conversion.namespace)
    if not refused:
        return converted
    # The models built above carry the refused defaults: build the tree again without them.
    conversion = _Conversion(_without_refused_defaults(schema, refused), model_name, given_models, max_depth)
    return _convert_root(conversion, _depth)
