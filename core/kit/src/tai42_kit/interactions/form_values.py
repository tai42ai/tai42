"""The values of a form by the schemas that describe them, each in the shape it has."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from functools import cached_property
from typing import Any, NamedTuple, override

from jsonschema import ValidationError
from jsonschema.protocols import Validator
from jsonschema.validators import extend

from tai42_kit.interactions.form_fields import FormShapes, Shape, holds
from tai42_kit.interactions.form_vocabulary import hidden_in_group, is_conditional
from tai42_kit.utils.data.json_schema_util import schema_validator


class _Group(dict[str, Any]):
    # A group's values, those that ``came`` for it, and the ``nodes`` that surely describe it.
    def __init__(self, values: Mapping[str, Any], came: Mapping[str, Any], nodes: list[dict[str, Any]]) -> None:
        super().__init__(values)
        self.came = came
        self.nodes = nodes


def _shown_only(dialect: type[Validator], joined: Callable[[Any], list[dict[str, Any]]]) -> type[Validator]:
    # The ``dialect`` asking nothing of the fields a group hides; ``joined`` gives the nodes a schema joins.
    def hidden(schema: Any, instance: Any) -> set[str]:
        if not isinstance(instance, _Group):
            return set()
        return hidden_in_group([*instance.nodes, *joined(schema)], instance.came)

    def properties(validator: Validator, declared: Any, instance: Any, schema: Any) -> Iterator[ValidationError]:
        left_out = hidden(schema, instance)
        shown = {name: prop for name, prop in declared.items() if name not in left_out}
        yield from dialect.VALIDATORS["properties"](validator, shown, instance, schema)

    def required(validator: Validator, names: Any, instance: Any, schema: Any) -> Iterator[ValidationError]:
        left_out = hidden(schema, instance)
        shown = [name for name in names if name not in left_out]
        yield from dialect.VALIDATORS["required"](validator, shown, instance, schema)

    def all_of(validator: Validator, members: Any, instance: Any, schema: Any) -> Iterator[ValidationError]:
        # Each member is judged in the group they join.
        if isinstance(instance, _Group):
            instance = _Group(instance, instance.came, [*instance.nodes, *joined(schema)])
        yield from dialect.VALIDATORS["allOf"](validator, members, instance, schema)

    read = {"properties": properties, "required": required, "allOf": all_of}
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


class Reading(NamedTuple):
    """How a form describes one value: the ``shape`` it surely has and, for each choice it leaves open, its shapes."""

    shape: Shape
    choices: list[list[Reading]]

    @property
    def shapes(self) -> list[Shape]:
        """Every shape the value may have."""
        return [shape for choice in self.choices for inner in choice for shape in inner.shapes] or [self.shape]


def _first_title(nodes: list[dict[str, Any]]) -> str | None:
    titles = (node.get("title") for node in nodes)
    return next((title for title in titles if isinstance(title, str) and title.strip()), None)


class FormValues(FormShapes):
    """The values of a form at any depth by the nodes of the shape each has."""

    def __init__(self, root: dict[str, Any], says: Callable[[dict[str, Any]], bool]) -> None:
        """Hold the form's ``root`` schema and what tells one shape from another."""
        super().__init__(root, says)
        self._readings: dict[tuple[Any, ...], tuple[Any, Reading]] = {}

    @cached_property
    def _hides(self) -> bool:
        return holds(self._root, is_conditional)

    @cached_property
    def _validator(self) -> Validator:
        return schema_validator(
            self.checked_root, _shown_only(self.dialect, lambda schema: self.parts([schema], chosen=False))
        )

    def reading(
        self,
        value: Any,
        schemas: list[Any],
        beside: list[Any],
        taken: frozenset[int] = frozenset(),
        *,
        came: Any = None,
    ) -> Reading:
        """How the ``schemas`` describe ``value``; ``beside`` what else is said of it, ``taken`` the choices it is in.

        ``came`` is the value before its hidden fields left it, None where it is the value itself.

        A choice's shapes are those the value fits once the fields its group hides are neither demanded nor read,
        else the one it lacks nothing but shown fields of (:meth:`shape_order`), else those of its type.
        """
        came = value if came is None else came
        key = (id(value), id(came), taken, tuple(map(id, schemas)), tuple(map(id, beside)))
        if key not in self._readings:
            read = self._reading(value, came, self.parts(schemas, chosen=False), self.parts(beside), taken)
            self._readings[key] = (value, came), read
        return self._readings[key][1]

    def _reading(
        self, value: Any, came: Any, nodes: list[dict[str, Any]], beside: list[dict[str, Any]], taken: frozenset[int]
    ) -> Reading:
        choices: list[list[Any]] = []
        while True:
            nodes, apart = self._joined(nodes)
            fresh = [choice for choice in apart if id(choice) not in taken]
            if not fresh:
                break
            for choice in fresh:
                fitting = self._fitting(value, came, nodes, choice, taken | {id(choice)})
                if len(fitting) == 1:
                    nodes = [*nodes, *self.parts(fitting, chosen=False)]
                else:
                    choices.append(fitting)
            taken |= set(map(id, fresh))
        open_choices = [
            [
                self._reading(value, came, [*nodes, *self.parts([member], chosen=False)], others, taken)
                for member in choice
            ]
            for choice, others in self._each(choices, beside)
        ]
        return Reading(Shape(nodes, beside), open_choices)

    def refused(self, value: Any, reading: Reading, refuse: Callable[[Any, Shape], list[Any]]) -> list[Any]:
        """What ``refuse`` finds wrong with a ``value`` by its ``reading``.

        A choice left open refuses the value only when each of its shapes does; what they all find counts, else
        what the first does. The choices of a value add up.
        """
        if not reading.choices:
            return refuse(value, reading.shape)
        faults: list[Any] = []
        for choice in reading.choices:
            found = [self.refused(value, shape, refuse) for shape in choice]
            if all(found):
                shared = [fault for fault in found[0] if all(fault in each for each in found)]
                faults.extend(fault for fault in shared or found[0] if fault not in faults)
        return faults

    def label(self, value: Any, place: Sequence[str | int]) -> str | None:
        """The title of the field at ``place`` in the form's ``value``, an item's that of its list.

        None where it states none, or where the value's shapes leave open which one holds.
        """
        described: list[list[Any]] = [[self._root]]
        titles: set[str] = set()
        for step in place:
            shapes = [shape for schemas in described for shape in self.reading(value, schemas, []).shapes]
            described = [self.within(shape.nodes, step) for shape in shapes]
            if not isinstance(step, str):
                value = value[step]
                continue
            is_given = isinstance(value, Mapping) and step in value
            value = value[step] if is_given else None
            titles = {title for schemas in described for title in self._titles(value, schemas, is_given=is_given)}
        return titles.pop() if len(titles) == 1 else None

    def _titles(self, value: Any, schemas: list[Any], *, is_given: bool) -> set[str]:
        # The title the ``schemas`` of a field state themselves, else that of each shape its ``value`` may have.
        own = _first_title([schema for schema in schemas if isinstance(schema, dict)])
        if own is not None:
            return {own}
        if not is_given:
            shapes = [self.parts(schemas, chosen=False)]
        else:
            shapes = [shape.nodes for shape in self.reading(value, schemas, []).shapes]
        return {title for title in map(_first_title, shapes) if title is not None}

    def judged(
        self,
        value: Any,
        member: Any,  # noqa: ARG002 - a reader of values judges a choice's member on the value as that member reads it
        taken: frozenset[int],  # noqa: ARG002 - a reader of values needs the choices already taken to end its reading
    ) -> Any:
        """The ``value`` as a ``member`` of a choice of shapes is judged on."""
        return value

    def _fitting(
        self, value: Any, came: Any, nodes: list[dict[str, Any]], choice: list[Any], taken: frozenset[int]
    ) -> list[Any]:
        faults = [self._faults(value, came, nodes, member, taken) for member in choice]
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

    def _faults(
        self, value: Any, came: Any, nodes: list[dict[str, Any]], member: Any, taken: frozenset[int]
    ) -> list[ValidationError]:
        # What a ``member`` of a choice refuses of a ``value`` that the ``nodes`` describe whatever its shape.
        judged = self.judged(value, member, taken)
        if self._hides:
            judged = self._grouped(judged, came, [*nodes, *self.parts([member], chosen=False)])
        return list(self._validator.evolve(schema=member).iter_errors(judged))

    def _grouped(self, judged: Any, came: Any, nodes: list[dict[str, Any]]) -> Any:
        # The ``judged`` value that ``came``, described by ``nodes``, with each group in it a :class:`_Group`.
        def inside(step: str | int) -> Any:
            return self._grouped(judged[step], came[step], self.parts(self.within(nodes, step), chosen=False))

        if isinstance(came, Mapping):
            return _Group({name: inside(name) for name in judged}, came, nodes)
        return [inside(place) for place in range(len(came))] if isinstance(came, list) else judged


def _joint(value: Any, read: list[Any]) -> Any:
    # ``value`` as ``read`` by each of the choices it is in: what any of them changes is changed, and a field
    # any of them leaves out is left out.
    if len(read) == 1:
        return read[0]
    if isinstance(value, Mapping):
        kept = [name for name in value if all(name in each for each in read)]
        return {name: _joint(value[name], [each[name] for each in read]) for name in kept}
    if isinstance(value, list):
        return [_joint(held, [each[place] for each in read]) for place, held in enumerate(value)]
    return next((each for each in read if each != value), value)


class ReadValues(FormValues):
    """Reads the values of a form at any depth, each by the shape it has once it is read."""

    @cached_property
    def _read(self) -> dict[tuple[Any, ...], Any]:
        # Every value read, with the value it was read from: an id names a value while it is held.
        return {}

    def value(self, value: Any, schemas: list[Any], taken: frozenset[int] = frozenset()) -> Any:
        """A ``value`` the ``schemas`` describe as it is read; where its shapes leave that open, it stays."""
        # A shape is judged on the value as it reads it, so what lies inside is asked for again: each is read once.
        nodes = self.parts(schemas, chosen=False)
        if not nodes or not isinstance(value, str | Mapping | list):
            return value
        key = (id(value), taken, *map(id, schemas))
        if key not in self._read:
            self._read[key] = value, self._read_as(value, self.reading(value, schemas, [], taken))
        return self._read[key][1]

    @override
    def judged(self, value: Any, member: Any, taken: frozenset[int]) -> Any:
        """The ``value`` as the shape ``member`` reads it."""
        return self.value(value, [member], taken)

    def _read_as(self, value: Any, reading: Reading) -> Any:
        if not reading.choices:
            return self._read_by(value, reading.shape.nodes)
        return _joint(
            value, [_agreed(value, [self._read_as(value, one) for one in choice]) for choice in reading.choices]
        )

    def _read_by(self, value: Any, nodes: list[dict[str, Any]]) -> Any:
        if isinstance(value, Mapping):
            left_out = self.left_out(value, nodes)
            shown = {name: held for name, held in value.items() if name not in left_out}
            return {name: self.value(held, self.within(nodes, name)) for name, held in shown.items()}
        if isinstance(value, list):
            return [self.value(item, self.within(nodes, place)) for place, item in enumerate(value)]
        return self.text(value, nodes)

    def left_out(
        self,
        values: Mapping[str, Any],  # noqa: ARG002 - an override finds the group's unread names in its values
        nodes: list[dict[str, Any]],  # noqa: ARG002 - an override finds the group's unread names by these schemas
    ) -> set[str]:
        """The names of a group's ``values``, described by ``nodes``, that are not read."""
        return set()

    def text(
        self,
        value: str,
        nodes: list[dict[str, Any]],  # noqa: ARG002 - an override reads a text by the format its schemas state
    ) -> str:
        """The text ``value``, described by ``nodes``, as it is read."""
        return value
