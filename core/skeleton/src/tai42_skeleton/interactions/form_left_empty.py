"""What a filled form leaves empty.

A field nothing is filled in counts as not given: a blank text the field does not list as a choice, a
list or an object in which nothing is filled in. A yes/no and a number are always filled in, and so is a
null: whether it may stand is the schema's to say.
A field its group hides was not asked for: it is not demanded, and one given is not read. A value no
schema describes counts as filled in.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple

from jsonschema import ValidationError
from tai42_kit.interactions.form_fields import FormShapes, fields_of
from tai42_kit.interactions.form_vocabulary import hidden_in_group, is_conditional


class _Fields(dict[str, Any]):
    # Fields of an object that ``came`` with all its values, and the names its schema has ``hidden`` for them.

    def __init__(self, came: Mapping[str, Any], hidden: set[str]) -> None:
        super().__init__()
        self.came = came
        self.hidden = hidden


def _as_came(fault: ValidationError) -> Mapping[str, Any]:
    # The values the object ``fault`` stands on came with; none where it stands on no object.
    held = fault.instance
    if isinstance(held, _Fields):
        return held.came
    return held if isinstance(held, Mapping) else {}


def _shows(fault: ValidationError, name: str, nodes: list[dict[str, Any]]) -> bool:
    # Whether the object a ``required`` fault stands on, which the ``nodes`` describe, shows its field ``name``:
    # by them and the schema that demands it, or, where that one does not declare it, by any shape of the object.
    demanding = [fault.schema] if isinstance(fault.schema, dict) else []
    if isinstance(fault.instance, _Fields) and not any(name in fields_of(node) for node in demanding):
        return name not in fault.instance.hidden
    return name not in hidden_in_group([*nodes, *demanding], _as_came(fault))


def asked_faults(
    faults: Iterable[ValidationError], answer: Mapping[str, Any], schema: dict[str, Any], *, prefill: bool = False
) -> list[ValidationError]:
    """The ``faults`` of ``answer``, one of :func:`filled`'s for a form ``schema``, that its person was asked about.

    A fault is asked unless it stands on or under a field its group hides, or it is a ``required`` fault whose
    every missing field its group hides, or it is a choice's whose picked shape lacks nothing shown. A choice of
    shapes is judged as it is written, ``required`` telling them apart. Where none fits, the shape is picked among
    those refused by nothing but required fields and what stands under hidden ones: the one refusing the fewest
    values, then declaring the most of the fields that came on the object it is chosen for, then missing the
    fewest shown fields, then the first.
    Whether a missing field is hidden is said by the group the schema that demands it is joined to; where that
    schema does not declare the field, by any shape of the object. Of a ``prefill``, what a hidden field holds is
    judged.
    """
    reader = _Reader(schema)
    asking, nodes = _Asking(reader, prefill=prefill), reader.parts([schema], chosen=False)
    lacks = ((fault, asking.lack(fault, nodes, answer)) for fault in faults)
    return [fault for fault, lack in lacks if lack is None or lack.asked]


def _shape_of(fault: ValidationError) -> int | None:
    # Which member of a choice a ``fault`` of its context is of; the member ``false`` leaves it unsaid.
    return int(fault.relative_schema_path[0]) if fault.relative_schema_path else None


class _Lack(NamedTuple):
    # What a fault, or a shape's faults together, find missing: how many values under hidden fields are refused,
    # and where the required fields stand that are shown and not given. Something of it is asked for where one is.
    refused: int
    missing: frozenset[tuple[str | int, ...]]

    @property
    def asked(self) -> bool:
        return bool(self.missing)


class _Asking:
    # Reads what the faults of a form's answer ask for.

    def __init__(self, reader: _Reader, *, prefill: bool) -> None:
        self._reader = reader
        self._prefill = prefill

    def lack(self, fault: ValidationError, nodes: list[dict[str, Any]], held: Any) -> _Lack | None:
        # What ``fault`` of the value ``held``, which the ``nodes`` describe, finds missing, or None for a fault
        # of another kind than a required field not given.
        found = self._missing(fault, self._reader.described(nodes, fault.relative_path))
        if not self._prefill and self._reader.hides(held, nodes, fault.relative_path):
            return _Lack(1, frozenset()) if found is None else found._replace(missing=frozenset())
        return found

    def told(self, fault: ValidationError, nodes: list[dict[str, Any]]) -> Told:
        # ``fault`` of a value the ``nodes`` describe, as :func:`told_fault` gives it.
        nodes = self._reader.described(nodes, fault.relative_path)
        own = Told(fault, _place(fault, nodes))
        if fault.validator not in ("oneOf", "anyOf") or not fault.context:
            return own
        rule: Any = fault.validator_value
        others = {_shape_of(inner) for inner in fault.context if inner.validator == "type" and not inner.relative_path}
        shapes = [index for index in range(len(rule)) if index not in others]
        if len(shapes) != 1:
            return own
        found = [inner for inner in fault.context if _shape_of(inner) == shapes[0]]
        shape = self._reader.joined_to(nodes, rule[shapes[0]])
        lacks = ((inner, self.lack(inner, shape, fault.instance)) for inner in found)
        return next((self.told(inner, shape) for inner, lack in lacks if lack is None or lack.asked), own)

    def _missing(self, fault: ValidationError, nodes: list[dict[str, Any]]) -> _Lack | None:
        rule: Any = fault.validator_value
        if fault.validator == "required":
            path = tuple(fault.absolute_path)
            if isinstance(rule, list):
                names = [name for name in rule if name not in fault.instance]
            else:
                # Draft-03's stands on the property, whose name ends its path and which the ``nodes`` describe.
                names, nodes = [fault.path[-1]], []
            return _Lack(0, frozenset((*path, name) for name in names if _shows(fault, str(name), nodes)))
        if fault.validator not in ("oneOf", "anyOf"):
            return None
        of_shape: dict[int, list[_Lack | None]] = {}
        for inner in fault.context:
            if not inner.relative_schema_path:
                continue  # the shape ``false``, which nothing fits
            index = int(inner.relative_schema_path[0])
            shape = self._reader.joined_to(nodes, rule[index])
            of_shape.setdefault(index, []).append(self.lack(inner, shape, fault.instance))
        came = _as_came(fault)
        fitting: list[tuple[tuple[int, int, int], _Lack]] = []
        for index, lacks in of_shape.items():
            missing = [lack for lack in lacks if lack is not None]
            if len(missing) < len(lacks):
                continue
            lack = _Lack(sum(lack.refused for lack in missing), frozenset().union(*(lack.missing for lack in missing)))
            order = self._reader.shape_order(rule[index], came, refused=lack.refused, missing=len(lack.missing))
            fitting.append((order, lack))
        return min(fitting, key=lambda shape: shape[0])[1] if fitting else None


class Told(NamedTuple):
    """The ``fault`` a person is told and the ``place`` in the answer of its field.

    The place of a ``required`` fault is that of the first field shown and missing.
    """

    fault: ValidationError
    place: tuple[str | int, ...]


def told_fault(fault: ValidationError, schema: dict[str, Any], *, prefill: bool = False) -> Told:
    """The ``fault`` of an answer to a form ``schema`` as a person is told it.

    That of a choice is what the one shape of the value's type refuses; where more than one shape is of it, the
    choice's own.
    """
    reader = _Reader(schema)
    return _Asking(reader, prefill=prefill).told(fault, reader.parts([schema], chosen=False))


def _place(fault: ValidationError, nodes: list[dict[str, Any]]) -> tuple[str | int, ...]:
    # Where in the answer the field of a ``fault`` stands, whose value the ``nodes`` describe.
    path = tuple(fault.absolute_path)
    names: Any = fault.validator_value
    if fault.validator != "required" or not isinstance(names, list):
        return path
    return (*path, *[name for name in names if name not in fault.instance and _shows(fault, name, nodes)][:1])


def filled(
    values: Mapping[str, Any], schema: dict[str, Any], sent: Mapping[str, Any] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The ``values`` of a form ``schema`` without the fields nothing is filled in, at any depth, and as they came.

    A list keeps all its items, each without its own such fields. The form's conditions read what was ``sent``,
    where that held more than the ``values``. :func:`asked_faults` reads the faults of either.
    """
    reader = _Reader(schema)
    return reader.fields(values, reader.shapes_of([[schema]]), values if sent is None else sent)[:2]


class _Reader(FormShapes):
    # Reads the values of a form ``root``, each by the shapes that differ in what they hide.

    def __init__(self, root: dict[str, Any]) -> None:
        super().__init__(root, is_conditional)
        self._read_shapes: dict[tuple[tuple[int, ...], ...], list[list[dict[str, Any]]]] = {}

    def shapes_of(self, ways: list[list[Any]]) -> list[list[dict[str, Any]]]:
        # The nodes of each shape a value may have that is described in one of several ``ways``, each the schemas
        # that describe it together. A form's rows ask for the same ones, so each is read once.
        key = tuple(tuple(map(id, schemas)) for schemas in ways)
        if key not in self._read_shapes:
            shapes = [shape.nodes for way in ways for shape in self.shapes(self.parts(way, chosen=False), [])]
            self._read_shapes[key] = [nodes for nodes in shapes if nodes]
        return self._read_shapes[key]

    def _ways_within(self, shapes: list[list[dict[str, Any]]], step: str | int) -> list[list[Any]]:
        # The ways the ``shapes`` of a value describe what stands at ``step`` of it, each once.
        ways = (self.within(nodes, step) for nodes in shapes)
        return list({tuple(map(id, way)): way for way in ways if way}.values())

    def joined_to(self, nodes: list[dict[str, Any]], member: Any) -> list[dict[str, Any]]:
        # The ``nodes`` of a value with those of the ``member`` of a choice it has.
        return [*nodes, *self.parts([member], chosen=False)]

    def described(self, nodes: list[dict[str, Any]], path: Iterable[str | int]) -> list[dict[str, Any]]:
        # The nodes that describe what stands at ``path`` of a value the ``nodes`` describe.
        for step in path:
            nodes = self.parts(self.within(nodes, step), chosen=False)
        return nodes

    def hides(self, held: Any, nodes: list[dict[str, Any]], path: Iterable[str | int]) -> bool:
        # Whether ``path`` of the value ``held``, which the ``nodes`` describe, leads to or through a field they
        # hide. The conditions of a choice inside it hide nothing here: which of its shapes holds is not known.
        for step in path:
            if isinstance(held, Mapping):
                came = held.came if isinstance(held, _Fields) else held
                if step in hidden_in_group(nodes, came):
                    return True
            nodes = self.described(nodes, [step])
            if not nodes:
                return False
            # Draft-03's fault of a field not given ends in a name the value does not hold.
            held = held.get(str(step)) if isinstance(held, Mapping) else held[step]
        return False

    def _offers(self, blank: str, shapes: list[list[dict[str, Any]]]) -> bool:
        # Whether ``blank`` is one of the choices a node of the ``shapes`` lists.
        nodes = (node for shape in shapes for node in self.parts(shape))
        return any(blank in (node.get("enum") or []) or ("const" in node and node["const"] == blank) for node in nodes)

    def read(self, value: Any, ways: list[list[Any]]) -> tuple[Any, Any, bool]:
        # ``value`` without the fields nothing is filled in, as it came, and whether anything is filled in it.
        shapes = self.shapes_of(ways)
        if not shapes:
            return value, value, True
        if isinstance(value, Mapping):
            return self.fields(value, shapes, value)
        if isinstance(value, list):
            read = [self.read(item, self._ways_within(shapes, place)) for place, item in enumerate(value)]
            return (
                [item for item, _, _ in read],
                [came for _, came, _ in read],
                any(is_filled for _, _, is_filled in read),
            )
        if isinstance(value, str) and not value.strip():
            return value, value, self._offers(value, shapes)
        return value, value, True

    def fields(
        self, values: Mapping[str, Any], shapes: list[list[dict[str, Any]]], sent: Mapping[str, Any]
    ) -> tuple[_Fields, _Fields, bool]:
        # The ``values`` of an object read, as they came, and whether a field it shows is filled in; a field any
        # of its ``shapes`` hides is hidden. The conditions read what was ``sent``.
        hidden = {name for nodes in shapes for name in hidden_in_group(nodes, sent)}
        fields, came = _Fields(sent, hidden), _Fields(sent, hidden)
        any_filled = False
        for name, held in values.items():
            if name in hidden:
                fields[name] = came[name] = held
                continue
            value, came[name], is_filled = self.read(held, self._ways_within(shapes, name))
            if is_filled:
                fields[name] = value
                any_filled = True
        return fields, came, any_filled
