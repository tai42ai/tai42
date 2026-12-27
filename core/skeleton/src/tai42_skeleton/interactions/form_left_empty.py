"""What a filled form leaves empty.

A field nothing is filled in counts as not given: a blank text the field does not list as a choice, a
list or an object in which nothing is filled in. A yes/no and a number are always filled in, and so is a
null: whether it may stand is the schema's to say.
A field its group hides was not asked for: it stands as it came. So does a value whose schema is
neither its field's own, nor its map's, nor the one its list gives every item: it counts as filled in.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tai42_kit.interactions.form_vocabulary import hidden_fields
from tai42_kit.utils.data.json_schema_util import referenced_schema

from tai42_skeleton.interactions.form_schema import form_schema_validator


def filled(values: Mapping[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """The ``values`` of a form ``schema`` without the fields nothing is filled in, at any depth.

    A list keeps all its items, each without its own such fields.
    """
    return _Reader(schema).read(values, [schema])[0]


class _Reader:
    # Reads the values of a form ``root``.

    def __init__(self, root: dict[str, Any]) -> None:
        self._root = root

    def _parts(self, schemas: list[Any]) -> list[dict[str, Any]]:
        # Every node of the root that says something of a value the ``schemas`` describe: each schema
        # itself, what it refers to, and the members it is joined of or chosen among.
        parts: dict[int, dict[str, Any]] = {}
        waiting = list(schemas)
        while waiting:
            node = waiting.pop()
            if not isinstance(node, dict) or id(node) in parts:
                continue
            parts[id(node)] = node
            if "$ref" in node:
                validator = form_schema_validator(self._root)
                waiting.append(referenced_schema(self._root, node["$ref"], validator, subject="form schema"))
            for keyword in ("allOf", "anyOf", "oneOf"):
                members = node.get(keyword)
                waiting.extend(members if isinstance(members, list) else [])
        return list(parts.values())

    def _offers(self, blank: str, parts: list[dict[str, Any]]) -> bool:
        # Whether ``blank`` is one of the choices the ``parts`` of a schema list.
        return any(blank in (part.get("enum") or []) or ("const" in part and part["const"] == blank) for part in parts)

    def read(self, value: Any, schemas: list[Any]) -> tuple[Any, bool]:
        # ``value`` without the fields nothing is filled in, and whether anything is filled in it.
        parts = self._parts(schemas)
        if not parts:
            return value, True
        if isinstance(value, Mapping):
            return self._fields(value, parts)
        if isinstance(value, list):
            whole = [part for part in parts if "prefixItems" not in part]
            items = [part["items"] for part in whole if isinstance(part.get("items"), dict)]
            read = [self.read(item, items) for item in value]
            return [item for item, _ in read], any(is_filled for _, is_filled in read)
        if isinstance(value, str) and not value.strip():
            return value, self._offers(value, parts)
        return value, True

    def _fields(self, values: Mapping[str, Any], parts: list[dict[str, Any]]) -> tuple[dict[str, Any], bool]:
        # The ``values`` of an object read, and whether a field it shows is filled in.
        properties = [part["properties"] for part in parts if isinstance(part.get("properties"), dict)]
        entries = [part["additionalProperties"] for part in parts if "additionalProperties" in part]
        if any(part.get("patternProperties") for part in parts):
            entries = []
        hidden = {name for declared in properties for name in hidden_fields(declared, values)}
        fields: dict[str, Any] = {}
        any_filled = False
        for name, held in values.items():
            if name in hidden:
                fields[name] = held
                continue
            described = [declared[name] for declared in properties if name in declared]
            value, is_filled = self.read(held, described or entries)
            if is_filled:
                fields[name] = value
                any_filled = True
        return fields, any_filled
