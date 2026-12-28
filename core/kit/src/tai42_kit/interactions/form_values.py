"""The values of a form by the schemas that describe them, each in the shape it has."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from functools import cached_property
from typing import Any

from jsonschema import ValidationError
from jsonschema.protocols import Validator
from jsonschema.validators import extend

from tai42_kit.interactions.form_fields import FormShapes, fields_of
from tai42_kit.interactions.form_vocabulary import hidden_fields
from tai42_kit.utils.data.json_schema_util import check_schema_rules, schema_validator


def _shown_only(dialect: type[Validator]) -> type[Validator]:
    # The ``dialect`` asking nothing of the fields a group's own conditions hide.
    def hidden(schema: Any, instance: Any) -> set[str]:
        return hidden_fields(fields_of(schema), instance) if isinstance(instance, Mapping) else set()

    def properties(validator: Validator, declared: Any, instance: Any, schema: Any) -> Iterator[ValidationError]:
        left_out = hidden(schema, instance)
        shown = {name: prop for name, prop in declared.items() if name not in left_out}
        yield from dialect.VALIDATORS["properties"](validator, shown, instance, schema)

    def required(validator: Validator, names: Any, instance: Any, schema: Any) -> Iterator[ValidationError]:
        left_out = hidden(schema, instance)
        shown = [name for name in names if name not in left_out]
        yield from dialect.VALIDATORS["required"](validator, shown, instance, schema)

    read = {"properties": properties, "required": required}
    return extend(dialect, {keyword: read[keyword] for keyword in read if keyword in dialect.VALIDATORS})


def _agreed(value: Any, read: list[Any]) -> Any:
    # ``value`` as every one of ``read`` has it. What they differ in stays as it is, and a field one of them
    # keeps is kept.
    if all(other == read[0] for other in read[1:]):
        return read[0]
    if isinstance(value, Mapping):
        kept = {name: [each[name] for each in read if name in each] for name in value}
        return {name: _agreed(value[name], held) for name, held in kept.items() if held}
    if isinstance(value, list):
        return [_agreed(held, [each[place] for each in read]) for place, held in enumerate(value)]
    return value


class FormValues(FormShapes):
    """The values of a form at any depth by the nodes of the shape each has."""

    @cached_property
    def _validator(self) -> Validator:
        # A form may be read before anything checked it, and a value is judged only by a schema that holds.
        check_schema_rules(self._root, self.dialect, subject="form schema")
        return schema_validator(self._root, self.dialect)

    @cached_property
    def _shown_validator(self) -> Validator:
        return schema_validator(self._root, _shown_only(self.dialect))

    def readings(
        self, value: Any, nodes: list[dict[str, Any]], taken: frozenset[int] = frozenset()
    ) -> list[list[dict[str, Any]]]:
        """The ``nodes`` with those of each shape ``value`` may have; ``taken`` are the choices it is in.

        A choice's shapes are those the value fits, else those it fits but for the fields they hide, else the one
        it lacks nothing but fields of (:meth:`shape_order`), else those of its type.
        """
        nodes, apart = self._joined(nodes)
        readings = [nodes]
        for choice in (choice for choice in apart if id(choice) not in taken):
            inner = taken | {id(choice)}
            shapes = [
                shape
                for member in self._fitting(value, choice, inner)
                for shape in self.readings(value, self.parts([member], chosen=False), inner)
            ]
            readings = [[*reading, *shape] for reading in readings for shape in shapes]
        return readings

    def refused(
        self, value: Any, schemas: list[Any], refuse: Callable[[Any, list[dict[str, Any]]], list[Any]]
    ) -> list[Any]:
        """What ``refuse`` finds wrong with a ``value`` the ``schemas`` describe, by the nodes of its shape.

        A value that may have several shapes is refused only when it is refused in each.
        """
        found = [refuse(value, nodes) for nodes in self.readings(value, self.parts(schemas, chosen=False))]
        return found[0] if found and all(found) else []

    def judged(self, value: Any, member: Any, taken: frozenset[int]) -> Any:
        """The ``value`` as a ``member`` of a choice of shapes is judged on."""
        return value

    def _fitting(self, value: Any, choice: list[Any], taken: frozenset[int]) -> list[Any]:
        judged = [self.judged(value, member, taken) for member in choice]
        faults = self._faults(judged, choice, self._validator)
        if all(faults):
            faults = self._faults(judged, choice, self._shown_validator)
        fitting = [member for member, found in zip(choice, faults, strict=True) if not found]
        if fitting:
            return fitting
        lacking = [
            (self.shape_order(member, value.keys(), refused=0, missing=len(found)), place)
            for place, (member, found) in enumerate(zip(choice, faults, strict=True))
            if isinstance(value, Mapping) and all(fault.validator == "required" for fault in found)
        ]
        typed = [
            member
            for member, found in zip(choice, faults, strict=True)
            if not any(fault.validator == "type" and not fault.absolute_path for fault in found)
        ]
        return [choice[place] for _, place in sorted(lacking)[:1]] or typed or choice

    def _faults(self, judged: list[Any], choice: list[Any], validator: Validator) -> list[list[ValidationError]]:
        shapes = zip(judged, choice, strict=True)
        return [list(validator.evolve(schema=member).iter_errors(value)) for value, member in shapes]


class ReadValues(FormValues):
    """Reads the values of a form at any depth, each by the shape it has once it is read."""

    def __init__(self, root: dict[str, Any], says: Callable[[dict[str, Any]], bool]) -> None:
        """Hold the form's ``root`` schema and what tells one shape from another."""
        super().__init__(root, says)
        self._read: dict[tuple[Any, ...], Any] = {}

    def value(self, value: Any, schemas: list[Any], taken: frozenset[int] = frozenset()) -> Any:
        """A ``value`` the ``schemas`` describe as it is read; where its shapes leave that open, it stays."""
        # A shape is judged on the value as it reads it, so what lies inside is asked for again: each is read once.
        nodes = self.parts(schemas, chosen=False)
        if not nodes or not isinstance(value, str | Mapping | list):
            return value
        key = (id(value), taken, *map(id, schemas))
        if key not in self._read:
            read = [self._read_by(value, reading) for reading in self.readings(value, nodes, taken)]
            self._read[key] = value, _agreed(value, read)
        return self._read[key][1]

    def judged(self, value: Any, member: Any, taken: frozenset[int]) -> Any:
        """The ``value`` as the shape ``member`` reads it."""
        return self.value(value, [member], taken)

    def _read_by(self, value: Any, nodes: list[dict[str, Any]]) -> Any:
        if isinstance(value, Mapping):
            left_out = self.left_out(value, nodes)
            shown = {name: held for name, held in value.items() if name not in left_out}
            return {name: self.value(held, self.within(nodes, name)) for name, held in shown.items()}
        if isinstance(value, list):
            return [self.value(item, self.within(nodes, place)) for place, item in enumerate(value)]
        return self.text(value, nodes)

    def left_out(self, values: Mapping[str, Any], nodes: list[dict[str, Any]]) -> set[str]:
        """The names of a group's ``values``, described by ``nodes``, that are not read."""
        return set()

    def text(self, value: str, nodes: list[dict[str, Any]]) -> str:
        """The text ``value``, described by ``nodes``, as it is read."""
        return value
