"""Which schemas of a form describe which of its values, at any depth: a field, a group's field, a row's.

A schema may say what it says of a value itself, by a ``$ref``, by the members an ``allOf`` joins and by the
shapes an ``anyOf`` or a ``oneOf`` chooses among.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator
from typing import Any

import jsonschema
from tai42_contract.interactions.models.form_choices import named_choices

from tai42_kit.utils.data.json_schema_util import referenced_schema, schema_validator_class

# A field name no form declares: what a map gives every field it does not name.
_UNNAMED = "\0"


def shape_choices(node: dict[str, Any]) -> list[list[Any]]:
    """The choices of shapes a schema ``node`` states, each its members; a list of named choices is none."""
    keywords = ("anyOf",) if named_choices(node) is not None else ("anyOf", "oneOf")
    return [node[keyword] for keyword in keywords if isinstance(node.get(keyword), list)]


def fields_of(node: dict[str, Any]) -> dict[str, Any]:
    """The fields a schema ``node`` declares itself."""
    declared = node.get("properties")
    return declared if isinstance(declared, dict) else {}


class FormFields:
    """The schemas of a form ``root`` by the values they describe."""

    def __init__(self, root: dict[str, Any]) -> None:
        """Hold the form's ``root`` schema and the validator class its ``$schema`` names."""
        self._root = root
        self.dialect = schema_validator_class(root, jsonschema.Draft202012Validator, subject="form schema")
        self._read_parts: dict[tuple[int, ...], list[dict[str, Any]]] = {}

    def parts(self, schemas: list[Any], *, chosen: bool = True) -> list[dict[str, Any]]:
        """Every node of the root that says something of a value the ``schemas`` describe.

        Each schema itself, what it refers to, the members it is joined of and, where ``chosen``, those it
        chooses among. A form's rows ask for the same ones, so each is read once.
        """
        key = (chosen, *map(id, schemas))
        if key not in self._read_parts:
            self._read_parts[key] = self._parts_of(schemas, ("allOf", "anyOf", "oneOf") if chosen else ("allOf",))
        return self._read_parts[key]

    def _parts_of(self, schemas: list[Any], joining: tuple[str, ...]) -> list[dict[str, Any]]:
        parts: dict[int, dict[str, Any]] = {}
        waiting = list(schemas)
        while waiting:
            node = waiting.pop()
            if not isinstance(node, dict) or id(node) in parts:
                continue
            parts[id(node)] = node
            if "$ref" in node:
                waiting.append(referenced_schema(self._root, node["$ref"], self.dialect, subject="form schema"))
            for keyword in joining:
                members = node.get(keyword)
                waiting.extend(members if isinstance(members, list) else [])
        return list(parts.values())

    def reach(self, schemas: list[Any]) -> Iterator[dict[str, Any]]:
        """Every node of the root the ``schemas`` lead to: their parts and those of the values inside, once each."""
        seen: set[int] = set()
        waiting = list(schemas)
        while waiting:
            for node in self.parts([waiting.pop()]):
                if id(node) not in seen:
                    seen.add(id(node))
                    yield node
                    inner = [*fields_of(node).values(), node.get("items"), node.get("additionalProperties")]
                    waiting.extend(schema for schema in inner if isinstance(schema, dict))

    def within(self, parts: list[dict[str, Any]], step: str | int) -> list[Any]:
        """The schemas the ``parts`` of a schema give the field, or the item, at ``step`` of a value."""
        if isinstance(step, int):
            whole = [part for part in parts if "prefixItems" not in part]
            return [part["items"] for part in whole if isinstance(part.get("items"), dict)]
        described = [declared[step] for declared in map(fields_of, parts) if step in declared]
        if described or any(part.get("patternProperties") for part in parts):
            return described
        return [part["additionalProperties"] for part in parts if "additionalProperties" in part]

    def declared_by(self, shape: Any) -> set[str]:
        """The fields a ``shape`` declares, itself or by any of its parts."""
        return {name for part in self.parts([shape]) for name in fields_of(part)}

    def shape_order(self, shape: Any, came: Collection[str], *, refused: int, missing: int) -> tuple[int, int, int]:
        """Where a ``shape`` stands among those a value lacks nothing but fields of; the least is picked.

        First the one refusing the fewest values, then declaring the most of the fields that ``came``, then
        ``missing`` the fewest.
        """
        return refused, -len(self.declared_by(shape) & set(came)), missing

    def joined(
        self, nodes: list[dict[str, Any]], tells: Callable[[list[Any]], bool]
    ) -> tuple[list[dict[str, Any]], list[list[Any]]]:
        """The ``nodes`` of a value with every shape of the choices they state that ``tells`` finds nothing in.

        The choices it finds something in are returned beside them, for their shapes to be read apart.
        """
        apart: list[list[Any]] = []
        nodes = list(nodes)
        held = {id(node) for node in nodes}
        for node in nodes:
            for choice in shape_choices(node):
                if tells(choice):
                    apart.append(choice)
                    continue
                shapes = [shape for shape in self.parts(choice, chosen=False) if id(shape) not in held]
                held.update(map(id, shapes))
                nodes.extend(shapes)
        return nodes, apart

    def positions(self, tells: Callable[[list[Any]], bool]) -> Iterator[list[dict[str, Any]]]:
        """The nodes that describe each value the form can hold, together, once for each shape it may have.

        The shapes of a choice ``tells`` finds nothing in are read as one.
        """
        waiting = [(self.parts([self._root], chosen=False), frozenset[int]())]
        seen: set[tuple[frozenset[int], frozenset[int]]] = set()
        while waiting:
            nodes, taken = waiting.pop()
            nodes, apart = self.joined(nodes, tells)
            key = (frozenset(map(id, nodes)), taken)
            if not nodes or key in seen:
                continue
            seen.add(key)
            choice = next((choice for choice in apart if id(choice) not in taken), None)
            if choice:
                shapes = [self.parts([member], chosen=False) for member in choice]
                waiting.extend(([*nodes, *shape], taken | {id(choice)}) for shape in shapes)
                continue
            yield nodes
            names = {name for node in nodes for name in fields_of(node)}
            inner = (self.parts(self.within(nodes, step), chosen=False) for step in (*names, _UNNAMED, 0))
            waiting.extend((described, frozenset()) for described in inner)
