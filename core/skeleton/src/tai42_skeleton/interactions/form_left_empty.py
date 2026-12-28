"""What a filled form leaves empty.

A field nothing is filled in counts as not given: a blank text the field does not list as a choice, a
list or an object in which nothing is filled in. A yes/no and a number are always filled in, and so is a
null: whether it may stand is the schema's to say.
A field its group hides was not asked for: it is not demanded, and one given stands as it came. So does
a value whose schema is neither its field's own, nor its map's, nor the one its list gives every item: it
counts as filled in.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple

from jsonschema import ValidationError
from tai42_kit.interactions.form_vocabulary import hidden_fields
from tai42_kit.utils.data.json_schema_util import referenced_schema

from tai42_skeleton.interactions.form_schema import form_schema_validator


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
    fewest, then the first.
    Whether a missing field is hidden is said by the condition of the schema that demands it; where that one does
    not declare the field, by any that describes the object. Of a ``prefill``, what a hidden field holds is judged.
    """
    asking = _Asking(_Reader(schema), prefill=prefill)
    lacks = ((fault, asking.lack(fault, schema, answer)) for fault in faults)
    return [fault for fault, lack in lacks if lack is None or lack.asked]


class _Lack(NamedTuple):
    # What a fault, or a shape's faults together, find missing: how many values under hidden fields are refused,
    # how many required fields are not given, and whether something of it is asked for.
    refused: int
    missing: int
    asked: bool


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
            return _Lack(1, 0, asked=False) if found is None else found._replace(asked=False)
        return found

    def _missing(self, fault: ValidationError) -> _Lack | None:
        rule: Any = fault.validator_value
        if fault.validator == "required":
            # Draft-03's stands on the property, whose name ends its path.
            names = [n for n in rule if n not in fault.instance] if isinstance(rule, list) else [fault.path[-1]]
            return _Lack(0, 1, any(_shows(fault, str(name)) for name in names))
        if fault.validator not in ("oneOf", "anyOf"):
            return None
        of_shape: dict[int, list[_Lack | None]] = {}
        for inner in fault.context:
            if not inner.relative_schema_path:
                continue  # the shape ``false``, which nothing fits
            index = int(inner.relative_schema_path[0])
            of_shape.setdefault(index, []).append(self.lack(inner, rule[index], fault.instance))
        came = _as_came(fault).keys()
        fitting: list[tuple[tuple[int, int, int], _Lack]] = []
        for index, lacks in of_shape.items():
            missing = [lack for lack in lacks if lack is not None]
            if len(missing) < len(lacks):
                continue
            named = len(self._reader.declared_by(rule[index]) & came)
            refused, counts, asked = zip(*missing, strict=True)
            lack = _Lack(sum(refused), sum(counts), any(asked))
            fitting.append(((lack.refused, -named, lack.missing), lack))
        return min(fitting, key=lambda shape: shape[0])[1] if fitting else None


def filled(
    values: Mapping[str, Any], schema: dict[str, Any], sent: Mapping[str, Any] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The ``values`` of a form ``schema`` without the fields nothing is filled in, at any depth, and as they came.

    A list keeps all its items, each without its own such fields. The form's conditions read what was ``sent``,
    where that held more than the ``values``. :func:`asked_faults` reads the faults of either.
    """
    reader = _Reader(schema)
    return reader.fields(values, reader.parts([schema]), values if sent is None else sent)[:2]


class _Reader:
    # Reads the values of a form ``root``.

    def __init__(self, root: dict[str, Any]) -> None:
        self._root = root
        self._read_parts: dict[tuple[int, ...], list[dict[str, Any]]] = {}

    def parts(self, schemas: list[Any], *, chosen: bool = True) -> list[dict[str, Any]]:
        # Every node of the root that says something of a value the ``schemas`` describe: each schema
        # itself, what it refers to, the members it is joined of and, where ``chosen``, those it chooses among.
        # A form's rows ask for the same ones, so each is read once.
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
                validator = form_schema_validator(self._root)
                waiting.append(referenced_schema(self._root, node["$ref"], validator, subject="form schema"))
            for keyword in joining:
                members = node.get(keyword)
                waiting.extend(members if isinstance(members, list) else [])
        return list(parts.values())

    def within(self, parts: list[dict[str, Any]], step: str | int) -> list[Any]:
        # The schemas the ``parts`` of a schema give the field, or the item, at ``step`` of a value.
        if isinstance(step, int):
            whole = [part for part in parts if "prefixItems" not in part]
            return [part["items"] for part in whole if isinstance(part.get("items"), dict)]
        properties = [part["properties"] for part in parts if isinstance(part.get("properties"), dict)]
        described = [declared[step] for declared in properties if step in declared]
        if described or any(part.get("patternProperties") for part in parts):
            return described
        return [part["additionalProperties"] for part in parts if "additionalProperties" in part]

    def declared_by(self, shape: Any) -> set[str]:
        # The fields a ``shape`` declares, itself or by any of its parts.
        return {name for part in self.parts([shape]) for name in part.get("properties") or {}}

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
            items = self.within(parts, 0)
            read = [self.read(item, items) for item in value]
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
