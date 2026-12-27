"""What an object JSON Schema declares of its fields, and the levels that forbid an undeclared property.

The typed-field table types a read in the read analysis; a closed level decides a read of an undeclared key.
"""

from collections.abc import Mapping
from typing import Any, NamedTuple

from tai42_kit.utils.data.jq_reads.paths import ElementStep, PathSegment

__all__ = [
    "DECLARED_TYPE_CATEGORY",
    "SCALAR_CATEGORIES",
    "ClosedLevel",
    "FieldDecl",
    "SchemaFacts",
    "declared_field",
    "object_schema_facts",
    "schema_fields",
]

# JSON-Schema `type` string → the jq value category it produces. jq has a
# single number type, so `integer` and `number` collapse. A union (type as a
# list) is never recorded as a field's type, so it stays unknown.
DECLARED_TYPE_CATEGORY: dict[str, str] = {
    "string": "string",
    "integer": "number",
    "number": "number",
    "boolean": "boolean",
    "array": "array",
    "object": "object",
    "null": "null",
}

# The three scalar categories a mismatch is decided over. A `null` literal is a
# presence test (`.f == null` is true when `.f` is absent/null, for any declared
# type), never constant-false — so `null` is deliberately not a scalar here and
# always passes.
SCALAR_CATEGORIES: frozenset[str] = frozenset({"string", "number", "boolean"})


class FieldDecl(NamedTuple):
    """A schema-typed field's declared facts the read analysis types the field by.

    The JSON-Schema `type` string, and the declared `enum` values as a tuple (None when the
    field declares no well-formed, non-empty `enum` list).
    """

    type: str
    enum: tuple[Any, ...] | None


class ClosedLevel(NamedTuple):
    """What one ``additionalProperties: false`` object level tells the field-read check.

    The property names it declares, and the two facts the report needs to be honest about a
    name that is missing from them.

    ``declared`` holds the DOT-FREE names only — the sole names a dotted jq tail can spell,
    and therefore the only ones membership may be decided against
    (:func:`_walk_object_schema`).

    ``bracket_only`` holds the declared names carrying a ``.``, which jq can address only
    through a bracket key (``.["meta.audit"]``). They decide nothing — a level
    declaring only such names still forbids every dotted read — but a report that listed
    just ``declared`` would tell an author the level declares NOTHING, so they are named
    alongside it.

    ``types`` holds the level's declared JSON-Schema ``type``(s) as a set (empty when the
    level declares none), which decides whether the forbidden read reads null or errors at
    run time.
    """

    declared: frozenset[str]
    bracket_only: frozenset[str]
    types: frozenset[str]


class SchemaFacts(NamedTuple):
    """What ONE object-rooted JSON Schema tells the static jq checks.

    ``fields`` maps each dotted path whose subschema declares a STRING ``type`` to its
    :class:`FieldDecl` — the typed-field table the read analysis reads.

    ``closed_children`` maps the dotted path of each object level that declares
    ``additionalProperties: false`` to that level's :class:`ClosedLevel` facts (the root
    level is keyed ``""``). Only a CLOSED level is recorded: JSON Schema permits
    undeclared properties unless the schema itself forbids them, so a field absent from
    an OPEN level is legitimately writable and can never be called unknown. A level
    carrying ``patternProperties`` is never recorded either, closed or not:
    ``additionalProperties`` only governs the properties NEITHER ``properties`` NOR
    ``patternProperties`` matched, so a pattern-matched name is legitimately writable
    there and its dotted path is not a fact this table can decide.
    """

    fields: dict[str, FieldDecl]
    closed_children: dict[str, ClosedLevel]


def _declared_types(schema: dict[str, Any]) -> frozenset[str]:
    """The JSON-Schema ``type``(s) one subschema declares, as a set.

    A single string type, the string members of a union (list-valued) type, or an empty set
    when the schema declares no usable type at all.
    """
    declared = schema.get("type")
    if isinstance(declared, str):
        return frozenset({declared})
    if isinstance(declared, list):
        return frozenset(entry for entry in declared if isinstance(entry, str))
    return frozenset()


def _walk_object_schema(
    schema: dict[str, Any],
    prefix: str,
    fields: dict[str, FieldDecl],
    closed_children: dict[str, ClosedLevel],
    level_types: frozenset[str],
) -> None:
    """Collect :class:`SchemaFacts` for one object schema into ``fields`` / ``closed_children``.

    Recurses under a ``<parent>.`` prefix. ``level_types`` is what the
    schema at THIS prefix declares as its ``type`` (:func:`_declared_types`), passed in rather
    than read here because an array level and its element object are collected under ONE
    dotted path: the path names the array, so the array's type — not the element's — is the
    type a key read straight through that path meets (an element step reaches the element).

    A path is recorded in ``fields`` only when its ``type`` is a string, with the field's ``enum``
    captured alongside when it is a non-empty list. A schema with no ``properties`` dict
    contributes nothing.

    An array schema's element fields are collected too, under the array's OWN dotted path (an
    element `score` of array `alpha` is keyed `alpha.score`): index and iterate steps are
    transparent in the analysis's paths (:func:`declared_field`), so `.alpha[0].score`,
    `.alpha[] | .score` and `.alpha.score` all meet the `alpha.score` entry. The descent fires
    ONLY for a single OBJECT ``items`` schema carrying ``properties``: a scalar-list element
    (``items: {type: string}``) has no field name to key, and union items (``anyOf`` or a
    list-valued ``type``), a missing-``type`` items schema, and tuple-form (list-valued)
    ``items`` all fail the strict object gate and are left untouched.

    A level is recorded as CLOSED only when it declares ``additionalProperties: false`` AND
    carries no ``patternProperties``: those two keywords compose — ``additionalProperties``
    applies to what neither ``properties`` nor ``patternProperties`` matched — so a level
    with patterns still admits every name a pattern matches, and calling it closed would
    condemn legitimate reads.

    A level with NO ``properties`` dict records nothing at all, closed or not — the walk
    returns before any of the above. Such a level is in fact the MAXIMALLY closed one
    (``additionalProperties: false`` with nothing declared forbids every name), but a schema
    that admits no property is far more often an unfinished or generated stub than an author's
    statement that the object is empty, so the tables stay silent rather than condemn every
    read under it on that reading.

    A property whose NAME carries a ``.`` decides NOTHING — no ``fields`` entry, no
    ``declared`` membership, no recursion. Both tables are keyed by DOTTED PATHS, so a key
    named ``"meta.audit"`` would be indistinguishable there from the real nested path ``meta``
    → ``audit``: recording it would state facts about a level the schema never described (and
    collide, last-write-wins, with that nested path if it exists). A read of such a key
    (``["meta.audit"]``) is untyped (:func:`declared_field`). A CLOSED level keeps the names
    it dropped in ``bracket_only`` — purely so its report can name them (:class:`ClosedLevel`),
    never so a verdict can rest on them.
    """
    props = schema.get("properties")
    if not isinstance(props, dict):
        return
    addressable = {name: sub for name, sub in props.items() if "." not in name}
    if schema.get("additionalProperties") is False and "patternProperties" not in schema:
        closed_children[prefix[:-1] if prefix else ""] = ClosedLevel(
            declared=frozenset(addressable),
            bracket_only=frozenset(name for name in props if "." in name),
            types=level_types,
        )
    for name, subschema in addressable.items():
        if not isinstance(subschema, dict):
            continue
        path = f"{prefix}{name}"
        declared = subschema.get("type")
        if isinstance(declared, str):
            enum = subschema.get("enum")
            fields[path] = FieldDecl(declared, tuple(enum) if isinstance(enum, list) and enum else None)
        if isinstance(subschema.get("properties"), dict):
            _walk_object_schema(subschema, f"{path}.", fields, closed_children, _declared_types(subschema))
        if declared == "array":
            items = subschema.get("items")
            if isinstance(items, dict) and items.get("type") == "object":
                _walk_object_schema(items, f"{path}.", fields, closed_children, _declared_types(subschema))


def declared_field(fields: Mapping[str, FieldDecl], path: tuple[PathSegment, ...]) -> FieldDecl | None:
    """The declared facts of the field the read ``path`` reaches in ``fields``, or ``None`` when it is untyped.

    One element step is transparent below a field declared ``array`` (its element fields are keyed under the
    array's own path, :func:`_walk_object_schema`) and types nothing anywhere else: below an object, an element of
    that array included, it streams the object's values, not a declared field. A read that ends on an element step,
    or that steps through a key carrying a ``.``, is untyped.
    """
    prefix = ""
    in_element = False
    for segment in path:
        if isinstance(segment, ElementStep):
            decl = fields.get(prefix) if prefix else None
            if in_element or decl is None or decl.type != "array":
                return None
            in_element = True
        elif "." in segment:
            return None
        else:
            prefix = f"{prefix}.{segment}" if prefix else segment
            in_element = False
    if not path or isinstance(path[-1], ElementStep):
        return None
    return fields.get(prefix)


def schema_fields(schema: dict[str, Any]) -> dict[str, FieldDecl]:
    """The typed-field table of one object JSON Schema (:func:`_walk_object_schema`), without its closed levels."""
    fields: dict[str, FieldDecl] = {}
    _walk_object_schema(schema, "", fields, {}, _declared_types(schema))
    return fields


def object_schema_facts(schema: object) -> SchemaFacts:
    """The :class:`SchemaFacts` of one JSON Schema: empty tables when ``schema`` is no dict."""
    fields: dict[str, FieldDecl] = {}
    closed_children: dict[str, ClosedLevel] = {}
    if isinstance(schema, dict):
        _walk_object_schema(schema, "", fields, closed_children, _declared_types(schema))
    return SchemaFacts(fields=fields, closed_children=closed_children)
