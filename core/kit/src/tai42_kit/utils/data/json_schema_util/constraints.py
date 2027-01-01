"""Schema-keyword → type / metadata mapping shared by both schema converters.

Maps a JSON-Schema ``type`` to its Python type and turns a schema's value
constraints (numeric bounds, string length/pattern, array length) into the
``annotated_types`` metadata a generated annotation carries.
"""

import math
import re
from collections.abc import Iterable
from fractions import Fraction
from typing import Annotated, Any, Literal, Union

import annotated_types as at
from pydantic import StringConstraints
from pydantic_core import SchemaError, SchemaValidator, core_schema

from tai42_kit.utils.data.json_schema_util.portable import _json_type_of


def _union_of(members: Iterable[Any]) -> Any:
    """The ``Union`` of ``members``, types known only at run time."""
    return Union[tuple(members)]  # noqa: UP007 - typing caches a union by its members alone, so a fold with ``|`` can change their order


def _some_subschemas(subschemas: list[Any], union: str, name: str) -> list[Any]:
    """The ``subschemas`` of the union at ``name``; one without any is refused, the refusal calling it ``union``."""
    if not subschemas:
        raise ValueError(f"JSON schema {union} must contain at least one subschema (at {name!r})")
    return subschemas


def _map_json_type(json_type: str) -> Any:
    type_mapping = {"string": str, "number": float, "integer": int, "boolean": bool, "null": type(None)}
    return type_mapping.get(json_type, Any)


def _integer_bound(keyword: str, bound: Any) -> int:
    """The whole-number bound saying what ``bound`` says of whole numbers: above 0.5 is above 0, at least 0.5 is 1."""
    if keyword in ("minimum", "exclusiveMaximum"):
        return math.ceil(bound)
    return math.floor(bound)


def _numeric_constraints(schema: dict[str, Any], json_type: str) -> list[Any]:
    """The bounds and the step ``schema`` puts on a value of ``json_type``, a number or an integer.

    An integer's bounds are said in whole numbers, and a whole number is a multiple of a fraction
    ``p/q`` in lowest terms exactly where it is a multiple of ``p``; pydantic takes no other form on
    an integer.
    """
    bounds = {"minimum": at.Ge, "maximum": at.Le, "exclusiveMinimum": at.Gt, "exclusiveMaximum": at.Lt}
    metadata: list[Any] = []
    for keyword, bound in bounds.items():
        if keyword in schema:
            value = schema[keyword]
            metadata.append(bound(_integer_bound(keyword, value) if json_type == "integer" else value))
    if "multipleOf" in schema:
        step = schema["multipleOf"]
        metadata.append(at.MultipleOf(Fraction(str(step)).numerator if json_type == "integer" else step))
    return metadata


def _pattern_constraint(pattern: str) -> StringConstraints:
    """The constraint a ``pattern`` puts on a text.

    Read by pydantic's default engine, and by Python's own only where the default one cannot
    read the pattern (it has no look-around): each accepts syntax the other refuses.
    """
    try:
        SchemaValidator(core_schema.str_schema(pattern=pattern))
    except SchemaError:
        return StringConstraints(pattern=re.compile(pattern))
    return StringConstraints(pattern=pattern)


def _string_constraints(schema: dict[str, Any]) -> list[Any]:
    metadata: list[Any] = []
    if "minLength" in schema:
        metadata.append(at.MinLen(schema["minLength"]))
    if "maxLength" in schema:
        metadata.append(at.MaxLen(schema["maxLength"]))
    if "pattern" in schema:
        metadata.append(_pattern_constraint(schema["pattern"]))
    return metadata


def _array_constraints(schema: dict[str, Any]) -> list[Any]:
    metadata: list[Any] = []
    if "minItems" in schema:
        metadata.append(at.MinLen(schema["minItems"]))
    if "maxItems" in schema:
        metadata.append(at.MaxLen(schema["maxItems"]))
    return metadata


def _value_constraint_metadata(schema: dict[str, Any], json_type: str) -> list[Any]:
    """Metadata objects carrying the constraints ``schema`` puts on a value of ``json_type``.

    A keyword of another type is a spec-level no-op for such a value.
    """
    if json_type in ("number", "integer"):
        return _numeric_constraints(schema, json_type)
    if json_type == "string":
        return _string_constraints(schema)
    if json_type == "array":
        return _array_constraints(schema)
    return []


def _constrained(annotation: Any, schema: dict[str, Any], json_type: str) -> Any:
    """``annotation``, the type of a ``json_type`` value of ``schema``, carrying that type's constraints."""
    metadata = _value_constraint_metadata(schema, json_type)
    return Annotated[annotation, *metadata] if metadata else annotation


def _literal(values: list[Any], schema: dict[str, Any]) -> Any:
    """The ``Literal`` of an ``enum``'s or ``const``'s ``values``, each under the constraints of its own type."""
    by_type: dict[str, list[Any]] = {}
    for value in values:
        by_type.setdefault(_json_type_of(value), []).append(value)
    if not any(_value_constraint_metadata(schema, json_type) for json_type in by_type):
        return Literal[tuple(values)]
    return _union_of(_constrained(Literal[tuple(members)], schema, json_type) for json_type, members in by_type.items())
