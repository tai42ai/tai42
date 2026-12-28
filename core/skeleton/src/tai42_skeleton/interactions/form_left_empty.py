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
from tai42_kit.interactions.form_fields import FormFields
from tai42_kit.interactions.form_vocabulary import hidden_fields


class _Fields(dict[str, Any]):
    # Fields of an object that ``came`` with all its values, and the names its schema has ``hidden`` for them.

    def __init__(self, came: Mapping[str, Any], hidden: set[str]) -> None:
        super().__init__()
        self.came = came
        self.hidden = hidden


def _declared(fault: ValidationError) -> dict[str, Any]:
    # The fields the schema of ``fault`` declares.
    schema = fault.schema
    return (schema.get("properties") or {}) if isinstance(schema, Mapping) else {}


def _as_came(fault: ValidationError) -> Mapping[str, Any]:
    # The values the object ``fault`` stands on came with; none where it stands on no object.
    held = fault.instance
    if isinstance(held, _Fields):
        return held.came
    return held if isinstance(held, Mapping) else {}


def _shows(fault: ValidationError, name: str) -> bool:
    # Whether the object a ``required`` fault stands on shows its field ``name``: by the condition of the
    # schema that demands it, or, where that one does not declare it, of any that describes the object.
    declared = _declared(fault)
    if name not in declared and isinstance(fault.instance, _Fields):
        return name not in fault.instance.hidden
    return name not in hidden_fields(declared, _as_came(fault))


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
    Whether a missing field is hidden is said by the condition of the schema that demands it; where that one does
    not declare the field, by any that describes the object. Of a ``prefill``, what a hidden field holds is judged.
    """
    asking = _Asking(_Reader(schema), prefill=prefill)
    lacks = ((fault, asking.lack(fault, schema, answer)) for fault in faults)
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

    def lack(self, fault: ValidationError, shape: Any, held: Any) -> _Lack | None:
        # What ``fault`` of the value ``held``, judged by ``shape``, finds missing, or None for a fault of
        # another kind than a required field not given.
        found = self._missing(fault)
        if not self._prefill and self._reader.hides(held, shape, fault.relative_path):
            return _Lack(1, frozenset()) if found is None else found._replace(missing=frozenset())
        return found

    def told(self, fault: ValidationError) -> ValidationError:
        if fault.validator not in ("oneOf", "anyOf") or not fault.context:
            return fault
        rule: Any = fault.validator_value
        others = {_shape_of(inner) for inner in fault.context if inner.validator == "type" and not inner.relative_path}
        shapes = [index for index in range(len(rule)) if index not in others]
        if len(shapes) != 1:
            return fault
        found = [inner for inner in fault.context if _shape_of(inner) == shapes[0]]
        lacks = ((inner, self.lack(inner, rule[shapes[0]], fault.instance)) for inner in found)
        return next((self.told(inner) for inner, lack in lacks if lack is None or lack.asked), fault)

    def _missing(self, fault: ValidationError) -> _Lack | None:
        rule: Any = fault.validator_value
        if fault.validator == "required":
            # Draft-03's stands on the property, whose name ends its path.
            names = [n for n in rule if n not in fault.instance] if isinstance(rule, list) else [fault.path[-1]]
            path = tuple(fault.absolute_path)
            return _Lack(0, frozenset((*path, name) for name in names if _shows(fault, str(name))))
        if fault.validator not in ("oneOf", "anyOf"):
            return None
        of_shape: dict[int, list[_Lack | None]] = {}
        for inner in fault.context:
            if not inner.relative_schema_path:
                continue  # the shape ``false``, which nothing fits
            index = int(inner.relative_schema_path[0])
            of_shape.setdefault(index, []).append(self.lack(inner, rule[index], fault.instance))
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


def told_fault(fault: ValidationError, schema: dict[str, Any], *, prefill: bool = False) -> ValidationError:
    """The ``fault`` of an answer to a form ``schema`` as a person is told it.

    That of a choice is what the one shape of the value's type refuses; where more than one shape is of it, the
    choice's own.
    """
    return _Asking(_Reader(schema), prefill=prefill).told(fault)


def fault_place(fault: ValidationError) -> tuple[str | int, ...]:
    """Where in the answer the field of a ``fault`` stands, that of a ``required`` one the first shown and missing."""
    path = tuple(fault.absolute_path)
    names: Any = fault.validator_value
    if fault.validator != "required" or not isinstance(names, list):
        return path
    return (*path, *[name for name in names if name not in fault.instance and _shows(fault, name)][:1])


def filled(
    values: Mapping[str, Any], schema: dict[str, Any], sent: Mapping[str, Any] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The ``values`` of a form ``schema`` without the fields nothing is filled in, at any depth, and as they came.

    A list keeps all its items, each without its own such fields. The form's conditions read what was ``sent``,
    where that held more than the ``values``. :func:`asked_faults` reads the faults of either.
    """
    reader = _Reader(schema)
    return reader.fields(values, reader.parts([schema]), values if sent is None else sent)[:2]


class _Reader(FormFields):
    # Reads the values of a form ``root``.

    def hides(self, held: Any, shape: Any, path: Iterable[str | int]) -> bool:
        # Whether ``path`` of the value ``held`` leads to or through a field hidden by the conditions of
        # ``shape``. Those of a choice inside it hide nothing here: which of its shapes holds is not known.
        schemas = [shape]
        for step in path:
            parts = self.parts(schemas, chosen=False)
            if isinstance(held, Mapping):
                came = held.came if isinstance(held, _Fields) else held
                if any(step in hidden_fields(part.get("properties") or {}, came) for part in parts):
                    return True
            schemas = self.within(parts, step)
            if not schemas:
                return False
            # Draft-03's fault of a field not given ends in a name the value does not hold.
            held = held.get(str(step)) if isinstance(held, Mapping) else held[step]
        return False

    def _offers(self, blank: str, parts: list[dict[str, Any]]) -> bool:
        # Whether ``blank`` is one of the choices the ``parts`` of a schema list.
        return any(blank in (part.get("enum") or []) or ("const" in part and part["const"] == blank) for part in parts)

    def read(self, value: Any, schemas: list[Any]) -> tuple[Any, Any, bool]:
        # ``value`` without the fields nothing is filled in, as it came, and whether anything is filled in it.
        parts = self.parts(schemas)
        if not parts:
            return value, value, True
        if isinstance(value, Mapping):
            return self.fields(value, parts, value)
        if isinstance(value, list):
            read = [self.read(item, self.within(parts, place)) for place, item in enumerate(value)]
            return (
                [item for item, _, _ in read],
                [came for _, came, _ in read],
                any(is_filled for _, _, is_filled in read),
            )
        if isinstance(value, str) and not value.strip():
            return value, value, self._offers(value, parts)
        return value, value, True

    def fields(
        self, values: Mapping[str, Any], parts: list[dict[str, Any]], sent: Mapping[str, Any]
    ) -> tuple[_Fields, _Fields, bool]:
        # The ``values`` of an object read, as they came, and whether a field it shows is filled in; its
        # conditions read what was ``sent``.
        properties = [part["properties"] for part in parts if isinstance(part.get("properties"), dict)]
        hidden = {name for declared in properties for name in hidden_fields(declared, sent)}
        fields, came = _Fields(sent, hidden), _Fields(sent, hidden)
        any_filled = False
        for name, held in values.items():
            if name in hidden:
                fields[name] = came[name] = held
                continue
            value, came[name], is_filled = self.read(held, self.within(parts, name))
            if is_filled:
                fields[name] = value
                any_filled = True
        return fields, came, any_filled
