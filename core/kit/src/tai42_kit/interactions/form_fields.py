"""Which schemas of a form describe which of its values, at any depth: a field, a group's field, a row's.

A schema may say what it says of a value itself, by a ``$ref``, by the members an ``allOf`` joins and by the
shapes an ``anyOf`` or a ``oneOf`` chooses among.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable, Collection, Iterator, Mapping
from functools import cached_property
from typing import Any, NamedTuple

import jsonschema
from tai42_contract.interactions.models.form_choices import named_choices

from tai42_kit.utils.data.json_schema_util import check_plain_json, referenced_schema, schema_validator_class


def by_place(part: dict[str, Any]) -> list[Any]:
    """The schemas a node ``part`` gives a list's items one by one, from the first; none where it does not."""
    listed = part.get("prefixItems", part.get("items"))
    return listed if isinstance(listed, list) else []


def _item_schema(part: dict[str, Any], place: int) -> Any:
    # What a node ``part`` says of the item at ``place`` of a list, None where it says nothing.
    listed = by_place(part)
    if place < len(listed):
        return listed[place]
    return part.get("items") if "prefixItems" in part or not listed else part.get("additionalItems")


def _by_pattern(part: dict[str, Any], name: str) -> list[Any]:
    # The schemas a node ``part`` gives the field ``name`` by a pattern of it.
    patterns = part.get("patternProperties")
    return (
        [schema for pattern, schema in patterns.items() if re.search(pattern, name)]
        if isinstance(patterns, dict)
        else []
    )


def shape_choices(node: dict[str, Any]) -> list[list[Any]]:
    """The choices of shapes a schema ``node`` states, each its members; a list of named choices is none."""
    keywords = ("anyOf",) if named_choices(node) is not None else ("anyOf", "oneOf")
    return [node[keyword] for keyword in keywords if isinstance(node.get(keyword), list) and node[keyword]]


def fields_of(node: dict[str, Any]) -> dict[str, Any]:
    """The fields a schema ``node`` declares itself."""
    declared = node.get("properties")
    return declared if isinstance(declared, dict) else {}


def holds(schema: Any, says: Callable[[dict[str, Any]], bool]) -> bool:
    """Whether any object at any depth of a form ``schema`` is one that ``says`` finds."""
    seen: set[int] = set()
    waiting = [schema]
    while waiting:
        node = waiting.pop()
        if not isinstance(node, dict | list) or id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, dict) and says(node):
            return True
        waiting.extend(node.values() if isinstance(node, dict) else node)
    return False


def statements(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the ``nodes`` that describe one value say of it: together, the first one's word standing, and each its own.

    A node is listed by itself, the others filling in what it leaves out, only where it says something else.
    """
    together: dict[str, Any] = {}
    for node in nodes:
        together = {**node, **together}
    apart = ({**together, **node} for node in nodes)
    return [together, *(stated for stated in apart if stated != together)]


def _inside(node: dict[str, Any]) -> list[Any]:
    # Every schema a ``node`` gives what lies directly inside its value.
    maps = [fields_of(node), node.get("patternProperties")]
    fields = [schema for named in maps if isinstance(named, dict) for schema in named.values()]
    return [*fields, *by_place(node), *(node.get(key) for key in ("additionalProperties", "items", "additionalItems"))]


class FormFields:
    """The schemas of a form ``root`` by the values they describe."""

    def __init__(self, root: dict[str, Any]) -> None:
        """Hold the form's ``root`` schema and the validator class its ``$schema`` names."""
        self._root = root
        self.dialect = schema_validator_class(root, jsonschema.Draft202012Validator, subject="form schema")
        self._read_parts: dict[tuple[int, ...], list[dict[str, Any]]] = {}

    @cached_property
    def _own(self) -> set[int]:
        # Every object and list of the form itself.
        own: set[int] = set()
        waiting: list[Any] = [self._root]
        while waiting:
            node = waiting.pop()
            if isinstance(node, dict | list) and id(node) not in own:
                own.add(id(node))
                waiting.extend(node.values() if isinstance(node, dict) else node)
        return own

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
                referred = referenced_schema(self._root, node["$ref"], self.dialect, subject="form schema")
                # What a meta-schema refers to is named from there, and it states no field.
                waiting.extend([referred] if id(referred) in self._own else [])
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
                    waiting.extend(schema for schema in _inside(node) if isinstance(schema, dict))

    def within(self, parts: list[dict[str, Any]], step: str | int) -> list[Any]:
        """The schemas the ``parts`` of a schema give the field, or the item, at ``step`` of a value."""
        if isinstance(step, int):
            items = (_item_schema(part, step) for part in parts)
            return [item for item in items if isinstance(item, dict)]
        described = [declared[step] for declared in map(fields_of, parts) if step in declared]
        described += [schema for part in parts for schema in _by_pattern(part, step)]
        if described:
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

    def label(self, place: Collection[str | int]) -> str | None:
        """The title the field at ``place`` in the form's values states, an item's that of its list; None for none."""
        schemas: list[Any] = [self._root]
        title = None
        for step in place:
            schemas = self.within(self.parts(schemas), step)
            if isinstance(step, str):
                titles = (schema.get("title") for schema in schemas if isinstance(schema, dict))
                title = next((title for title in titles if isinstance(title, str) and title.strip()), None)
        return title


class Position(NamedTuple):
    """The ``nodes`` that describe a value a form can hold, in one of its shapes.

    ``field`` is the field it stands in, ``None`` for the form itself; ``listed`` says that it is an item of
    that field's list or an entry of its map.
    """

    field: str | None
    nodes: list[dict[str, Any]]
    listed: bool


class Scope(NamedTuple):
    """Fields that stand beside each other, each as its schemas state it.

    ``root`` says that they are the form's own; ``listed`` that it is the one item of a list or a map, which
    stands beside nothing.
    """

    fields: dict[str, Any]
    root: bool
    listed: bool


class FormShapes(FormFields):
    """The fields of a form by the shape a value has, where its shapes differ in what ``says`` finds in a node."""

    def __init__(self, root: dict[str, Any], says: Callable[[dict[str, Any]], bool]) -> None:
        """Hold the form's ``root`` schema and what tells one shape from another."""
        super().__init__(root)
        self._says = says
        self._told: dict[int, bool] = {}

    def _tells(self, choice: list[Any]) -> bool:
        # Whether it matters which shape of a ``choice`` a value has.
        if id(choice) not in self._told:
            self._told[id(choice)] = any(map(self._says, self.reach(choice)))
        return self._told[id(choice)]

    def _joined(self, nodes: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[list[Any]]]:
        # The ``nodes`` of a value with every shape of the choices that do not matter, and the choices that do.
        apart: list[list[Any]] = []
        nodes = list(nodes)
        held = {id(node) for node in nodes}
        for node in nodes:
            for choice in shape_choices(node):
                if self._tells(choice):
                    apart.append(choice)
                    continue
                shapes = [shape for shape in self.parts(choice, chosen=False) if id(shape) not in held]
                held.update(map(id, shapes))
                nodes.extend(shapes)
        return nodes, apart

    def shapes(self, nodes: list[dict[str, Any]], taken: frozenset[int] = frozenset()) -> list[list[dict[str, Any]]]:
        """The ``nodes`` of a value with those of each shape it may have; ``taken`` are the choices it is in."""
        nodes, apart = self._joined(nodes)
        choice = next((choice for choice in apart if id(choice) not in taken), None)
        if choice is None:
            return [nodes]
        members = ([*nodes, *self.parts([member], chosen=False)] for member in choice)
        return [shape for member in members for shape in self.shapes(member, taken | {id(choice)})]

    def positions(self) -> Iterator[Position]:
        """Every value the form can hold, once for each shape it may have, the form itself first."""
        waiting = deque([Position(None, self.parts([self._root], chosen=False), listed=False)])
        seen: set[tuple[frozenset[int], bool]] = set()
        while waiting:
            field, described, listed = waiting.popleft()
            for nodes in self.shapes(described):
                key = (frozenset(map(id, nodes)), listed)
                if not nodes or key in seen:
                    continue
                seen.add(key)
                yield Position(field, nodes, listed)
                for name in dict.fromkeys(name for node in nodes for name in fields_of(node)):
                    waiting.append(Position(name, self.parts(self.within(nodes, name), chosen=False), listed=False))
                for schemas in self._listed(nodes):
                    waiting.append(Position(field, self.parts(schemas, chosen=False), listed=True))

    def _listed(self, nodes: list[dict[str, Any]]) -> Iterator[list[Any]]:
        # The schemas of each entry of a map, by a pattern or any other, and of each item of a list, by its place
        # or any after.
        for node in nodes:
            patterns = node.get("patternProperties")
            yield from ([schema] for schema in (patterns.values() if isinstance(patterns, dict) else ()))
        yield [node["additionalProperties"] for node in nodes if "additionalProperties" in node]
        yield from (self.within(nodes, place) for place in range(max(len(by_place(node)) for node in nodes) + 1))

    def scopes(self) -> Iterator[Scope]:
        """The fields of the form, of each of its groups and of each list's item, as a rule reads them.

        A field stated in more than one way comes once in each, beside the others as they are first stated. One
        that another shape of its group declares is among them.
        """
        for field, nodes, listed in self.positions():
            if listed:
                name = "additionalProperties" if field is None else field
                yield from (Scope({name: stated}, root=False, listed=True) for stated in statements(nodes))
            declared = [*map(fields_of, nodes), *map(fields_of, self.parts(list(nodes)))]
            names = dict.fromkeys(name for fields in declared for name in fields)
            stated = {name: self._stated(name, declared, own=len(nodes)) for name in names}
            if not stated:
                continue
            first = {name: ways[0] for name, ways in stated.items()}
            yield Scope(first, root=field is None, listed=False)
            for name, ways in stated.items():
                yield from (Scope({**first, name: way}, root=field is None, listed=False) for way in ways[1:])

    def _stated(self, name: str, declared: list[dict[str, Any]], *, own: int) -> list[Any]:
        # The ways the field ``name`` is stated by the first ``own`` of what is ``declared``, else by any.
        schemas = [fields[name] for fields in declared[:own] if name in fields]
        schemas = schemas or [fields[name] for fields in declared if name in fields]
        shapes = self.shapes(self.parts(schemas, chosen=False))
        ways: list[Any] = []
        for stated in (stated for shape in shapes if shape for stated in statements(shape)):
            if stated not in ways:
                ways.append(stated)
        return ways or schemas[:1]

    def rewritten(
        self, edit: Callable[[list[dict[str, Any]]], Iterator[tuple[dict[str, Any], dict[str, Any]]]]
    ) -> dict[str, Any]:
        """The form with the nodes ``edit`` names, of those that describe a value, replaced by what it gives for them.

        A node two values share is replaced where it gives one thing for both. The form itself is returned
        when nothing changes. Raises ``ValueError`` for one nested too deeply, or one that holds itself.
        """
        edits: dict[int, dict[str, Any]] = {}
        for position in self.positions():
            for node, written in edit(position.nodes):
                edits[id(node)] = written if edits.get(id(node), written) == written else node
        try:
            return _replaced(self._root, edits)
        except RecursionError as exc:
            check_plain_json(self._root, subject="form schema")
            raise ValueError("form schema nests too deeply to check") from exc


def _replaced(node: Any, edits: Mapping[int, dict[str, Any]]) -> Any:
    # ``node`` with every node in it that ``edits`` names replaced, itself where it holds none.
    if isinstance(node, list):
        items = [_replaced(item, edits) for item in node]
        return node if all(new is old for new, old in zip(items, node, strict=True)) else items
    if not isinstance(node, dict):
        return node
    edited = edits.get(id(node), node)
    members = {key: _replaced(value, edits) for key, value in edited.items()}
    unchanged = edited is node and all(members[key] is value for key, value in node.items())
    return node if unchanged else members
