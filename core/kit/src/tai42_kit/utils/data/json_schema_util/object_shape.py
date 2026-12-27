"""What one Python type can say of an object schema, shared by both schema converters.

A Python type has one set of fields, so the properties that the combinators of an object state are
brought together with the object's own.
"""

from __future__ import annotations

from typing import Any, NamedTuple

from tai42_kit.utils.data.json_schema_util.schema_places import _followed


def _keeps_own_properties(schema: dict[str, Any]) -> bool:
    """Whether ``schema`` is an object declaring properties of its own beside a combinator."""
    json_type = schema.get("type", "object")
    return (
        bool(schema.get("properties"))
        and any(keyword in schema for keyword in ("anyOf", "oneOf", "allOf"))
        and (json_type == "object" or (isinstance(json_type, list) and "object" in json_type))
    )


def _properties_with_alternatives(root: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """The properties of the object ``schema``, with those its ``anyOf``/``oneOf`` members add.

    One signature cannot say which member a property belongs to, so an added property may be of
    the type any member gives it. A property the object declares itself is its own, and an object
    that restricts its other keys takes none.
    """
    own: dict[str, Any] = schema.get("properties", {})
    if schema.get("additionalProperties", True) is not True:
        return own
    added: dict[str, list[Any]] = {}
    for member in (*schema.get("anyOf", []), *schema.get("oneOf", [])):
        target = _followed(root, member)
        if isinstance(target, dict):
            for name, sub in target.get("properties", {}).items():
                if name not in own:
                    added.setdefault(name, []).append(sub)
    return {**own, **{name: subs[0] if len(subs) == 1 else {"anyOf": subs} for name, subs in added.items()}}


class _MergedObject(NamedTuple):
    properties: dict[str, Any]
    required: set[str]
    # False where a member's reference names no place, so that what the member states is not known.
    known: bool


def _merged_object(root: dict[str, Any], schema: dict[str, Any], within: tuple[int, ...] = ()) -> _MergedObject:
    """The object ``schema`` with what every member of its ``allOf`` states of it, their own members' included.

    A property stated more than once is of the first type stated, the object's own before its members'.
    ``within`` holds the objects being merged, so that one extending itself ends.
    """
    within = (*within, id(schema))
    properties = dict(_properties_with_alternatives(root, schema))
    required = set(schema.get("required", []))
    known = True
    for member in schema.get("allOf", []):
        base = _followed(root, member)
        if base is None:
            known = False
        if not isinstance(base, dict) or id(base) in within:
            continue
        merged = _merged_object(root, base, within)
        for name, sub in merged.properties.items():
            properties.setdefault(name, sub)
        required |= merged.required
        known = known and merged.known
    return _MergedObject(properties, required, known)
