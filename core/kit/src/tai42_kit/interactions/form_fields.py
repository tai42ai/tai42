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
from tai42_contract.interactions.models.form_dates import TIME_OF_KEY

from tai42_kit.utils.data.json_schema_util import (
    check_plain_json,
    check_schema_rules,
    referenced_schema,
    schema_validator_class,
)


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


def with_words(stated: dict[str, Any], beside: list[dict[str, Any]]) -> dict[str, Any]:
    """The field as ``stated``, with the format and the type it leaves out where a node ``beside`` it says them."""
    for node in beside:
        if "format" in node and "format" not in stated and stated.get("type", node.get("type")) == node.get("type"):
            return {**{key: node[key] for key in ("type", "format") if key in node}, **stated}
        if "format" in stated and "type" not in stated and "type" in node:
            return {"type": node["type"], **stated}
    return stated


def own_fields(schema: dict[str, Any]) -> dict[str, Any]:
    """The fields of the form ``schema`` itself, those it refers to, joins or chooses among included."""
    fields: dict[str, Any] = {}
    for node in FormFields(schema).parts([schema]):
        fields = {**fields, **{name: prop for name, prop in fields_of(node).items() if name not in fields}}
    return fields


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
    def checked_root(self) -> dict[str, Any]:
        """The form's ``root``; ``ValueError`` where it breaks the JSON Schema rules, as a stored one may."""
        check_schema_rules(self._root, self.dialect, subject="form schema")
        return self._root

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
                waiting.extend(reversed(members) if isinstance(members, list) else [])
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
        described += [schema for part in parts for schema in self._by_pattern(part, step)]
        if described:
            return described
        return [part["additionalProperties"] for part in parts if "additionalProperties" in part]

    def _by_pattern(self, part: dict[str, Any], name: str) -> list[Any]:
        # The schemas a node ``part`` of the form gives the field ``name`` by a pattern of it. Only a pattern of
        # a form that holds the rules is read.
        patterns = part.get("patternProperties")
        if not patterns or not self.checked_root:
            return []
        return [schema for pattern, schema in patterns.items() if re.search(pattern, name)]

    def declared_by(self, shape: Any) -> set[str]:
        """The fields a ``shape`` declares, itself or by any of its parts."""
        return {name for part in self.parts([shape]) for name in fields_of(part)}

    def shape_order(self, shape: Any, came: Collection[str], *, refused: int, missing: int) -> tuple[int, int, int]:
        """Where a ``shape`` stands among those a value lacks nothing but fields of; the least is picked.

        First the one refusing the fewest values, then declaring the most of the fields that ``came``, then
        ``missing`` the fewest.
        """
        return refused, -len(self.declared_by(shape) & set(came)), missing


class Shape(NamedTuple):
    """The ``nodes`` that describe a value in one of its shapes, and those of the choices ``beside`` it.

    The nodes hold what always holds and one member of one choice; what the other choices of the same value say
    is only ``beside``.
    """

    nodes: list[dict[str, Any]]
    beside: list[dict[str, Any]]


class Position(NamedTuple):
    """A value a form can hold, in one ``shape``.

    ``field`` is the field it stands in, ``None`` for the form itself; ``listed`` says that it is an item of
    that field's list or an entry of its map.
    """

    field: str | None
    shape: Shape
    listed: bool


class Scope(NamedTuple):
    """Fields that stand beside each other, each as its schemas state it.

    ``listed`` says that it is the one item of a list or a map, which stands beside nothing; ``root`` that the
    fields are the form's own.
    """

    fields: dict[str, Any]
    root: bool
    listed: bool


def _named_by(prop: Any) -> list[str]:
    # The fields of its group the field ``prop`` names.
    if not isinstance(prop, dict):
        return []
    predicate = prop.get("visibleWhen")
    named = [
        prop.get("rangeStart"),
        prop.get(TIME_OF_KEY),
        predicate.get("field") if isinstance(predicate, dict) else None,
    ]
    return [name for name in named if isinstance(name, str)]


def _ways(shapes: list[Shape]) -> list[Any]:
    # The ways the ``shapes`` of one value state it, each once.
    ways: list[Any] = []
    for shape in (shape for shape in shapes if shape.nodes):
        for stated in (with_words(stated, shape.beside) for stated in statements(shape.nodes)):
            if stated not in ways:
                ways.append(stated)
    return ways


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

    def shapes(
        self, nodes: list[dict[str, Any]], beside: list[dict[str, Any]], taken: frozenset[int] = frozenset()
    ) -> list[Shape]:
        """The shapes of a value the ``nodes`` describe: what always holds with one member of one choice at a time.

        A choice inside a member is read with that member. ``taken`` are the choices already read, ``beside``
        what they say.
        """
        nodes, apart = self._joined(nodes)
        choices = [choice for choice in apart if id(choice) not in taken]
        if not choices:
            return [Shape(nodes, beside)]
        inner = taken | set(map(id, choices))
        return [
            shape
            for choice, others in self._each(choices, beside)
            for member in choice
            for shape in self.shapes([*nodes, *self.parts([member], chosen=False)], others, inner)
        ]

    def _each(
        self, choices: list[list[Any]], beside: list[dict[str, Any]]
    ) -> Iterator[tuple[list[Any], list[dict[str, Any]]]]:
        # Each of the ``choices`` of one value with what stands beside it.
        for choice in choices:
            yield (
                choice,
                [*beside, *self.parts([member for other in choices if other is not choice for member in other])],
            )

    def positions(self) -> Iterator[Position]:
        """Every value the form can hold, once for each shape it may have, the form itself first."""
        waiting: deque[tuple[str | None, Shape, bool]] = deque()
        seen: set[tuple[frozenset[int], bool]] = set()

        def add(field: str | None, schemas: list[Any], beside: list[Any], *, listed: bool) -> None:
            nodes = self.parts(schemas, chosen=False)
            key = (frozenset(map(id, nodes)), listed)
            if nodes and key not in seen:
                seen.add(key)
                waiting.append((field, Shape(nodes, self.parts(beside)), listed))

        add(None, [self._root], [], listed=False)
        while waiting:
            field, described, listed = waiting.popleft()
            for shape in self.shapes(*described):
                nodes, beside = shape
                yield Position(field, shape, listed)
                for name in dict.fromkeys(name for node in nodes for name in fields_of(node)):
                    add(name, self.within(nodes, name), self.within(beside, name), listed=False)
                for schemas in self._listed(nodes):
                    add(field, schemas, [], listed=True)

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
        that only another shape of its group declares is there where a field names it.
        """
        for field, (nodes, beside), listed in self.positions():
            if listed:
                name = "additionalProperties" if field is None else field
                yield from (Scope({name: way}, root=False, listed=True) for way in _ways([Shape(nodes, beside)]))
            own = {name: self._stated(name, nodes, beside) for node in nodes for name in fields_of(node)}
            if not own:
                continue
            others = self.parts([*nodes, *beside])
            first = {name: ways[0] for name, ways in own.items()}
            yield Scope(self._with_named(first, others), root=field is None, listed=False)
            for name, ways in own.items():
                for way in ways[1:]:
                    yield Scope(self._with_named({**first, name: way}, others), root=field is None, listed=False)

    def _stated(self, name: str, nodes: list[dict[str, Any]], beside: list[dict[str, Any]]) -> list[Any]:
        # The ways the ``nodes`` of a group state its field ``name``.
        schemas = [declared[name] for declared in map(fields_of, nodes) if name in declared]
        others = [declared[name] for declared in map(fields_of, beside) if name in declared]
        return _ways(self.shapes(self.parts(schemas, chosen=False), self.parts(others))) or schemas[:1]

    def _with_named(self, fields: dict[str, Any], others: list[dict[str, Any]]) -> dict[str, Any]:
        # The ``fields`` with those they name that only ``others`` of the group declare.
        fields = dict(fields)
        waiting = [name for prop in fields.values() for name in _named_by(prop)]
        while waiting:
            name = waiting.pop()
            ways = [] if name in fields else [way for node in others for way in self._stated(name, [node], [])]
            if ways:
                # Each shape states it its own way, and a range needs one that is a date.
                dates = (way for way in ways if isinstance(way, dict) and way.get("format") in ("date", "date-time"))
                fields[name] = next(dates, ways[0])
                waiting.extend(_named_by(fields[name]))
        return fields

    def rewritten(self, edit: Callable[[Shape], Iterator[tuple[dict[str, Any], dict[str, Any]]]]) -> dict[str, Any]:
        """The form with the nodes ``edit`` names, of those that describe a value, replaced by what it gives for them.

        A node two values share is replaced where it gives one thing for both. The form itself is returned
        when nothing changes. Raises ``ValueError`` for one nested too deeply, or one that holds itself.
        """
        edits: dict[int, dict[str, Any]] = {}
        for position in self.positions():
            for node, written in edit(position.shape):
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
