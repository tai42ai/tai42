"""The one spelling of a form's times: an hour of two digits, and an instant with its offset.

A time is written so at every depth of a form, by the schemas that describe it. Where they leave open whether
a value is a time or a text, it stays as it is.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from functools import cached_property
from typing import Any
from zoneinfo import ZoneInfo

from jsonschema.protocols import Validator
from tai42_contract.interactions.models.form_choices import named_choices

from tai42_kit.interactions.form_fields import FormFields, fields_of
from tai42_kit.interactions.form_vocabulary import TYPED_TIME_PATTERN
from tai42_kit.utils.data.json_schema_util import check_plain_json, check_schema_rules, schema_validator

_TYPED_TIME = re.compile(TYPED_TIME_PATTERN)
_CLOCK_DATE_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2})?")


def written_time(value: str) -> str:
    """A time typed with a one-digit hour (``9:30``) with two; any other value as it is."""
    return f"0{value}" if _TYPED_TIME.fullmatch(value) and value[1] == ":" else value


def written_date_time(value: str, time_zone: str | None) -> str:
    """A date and time without an offset (``YYYY-MM-DDTHH:MM[:SS]``) as the clock time of ``time_zone``, offset written.

    A value that carries an offset, names no real calendar time or comes with no ``time_zone`` is
    returned as it is.
    """
    if time_zone is None or not _CLOCK_DATE_TIME.fullmatch(value):
        return value
    try:
        clock = datetime.fromisoformat(value)
    except ValueError:
        return value
    return clock.replace(tzinfo=ZoneInfo(time_zone)).isoformat()


def _has_times(node: Any) -> bool:
    # Whether any schema of a form ``node`` names a time's format.
    if isinstance(node, list):
        return any(map(_has_times, node))
    if not isinstance(node, dict):
        return False
    return node.get("format") in ("time", "date-time") or any(map(_has_times, node.values()))


def _agreed(value: Any, written: list[Any]) -> Any:
    # ``value`` as every one of ``written`` writes it; what they differ in stays as it is.
    if all(other == written[0] for other in written[1:]):
        return written[0]
    if isinstance(value, Mapping):
        return {name: _agreed(held, [each[name] for each in written]) for name, held in value.items()}
    if isinstance(value, list):
        return [_agreed(held, [each[place] for each in written]) for place, held in enumerate(value)]
    return value


class _Times:
    # Writes the times of a form ``root``'s values.

    def __init__(self, root: dict[str, Any], time_zone: str | None) -> None:
        self._root = root
        self.fields = FormFields(root)
        self._time_zone = time_zone
        self._told: dict[int, bool] = {}
        self._read_values: dict[tuple[Any, ...], Any] = {}

    @cached_property
    def _validator(self) -> Validator:
        # A form may be written before anything checked it, and a value is judged only by a schema that holds.
        check_schema_rules(self._root, self.fields.dialect, subject="form schema")
        return schema_validator(self._root, self.fields.dialect)

    def tells(self, choice: list[Any]) -> bool:
        # Whether a ``choice`` of shapes names a time anywhere, so that which shape a value has matters.
        if id(choice) not in self._told:
            formats = (node.get("format") for node in self.fields.reach(choice))
            self._told[id(choice)] = any(each in ("time", "date-time") for each in formats)
        return self._told[id(choice)]

    def spelled(self, value: Any, nodes: list[dict[str, Any]]) -> Any:
        # A text all the ``nodes`` describe, in its one spelling where they name the format of a time alone.
        formats = [node["format"] for node in nodes if "format" in node]
        if not isinstance(value, str) or not formats or any(each != formats[0] for each in formats):
            return value
        if formats[0] == "time":
            return written_time(value)
        return written_date_time(value, self._time_zone) if formats[0] == "date-time" else value

    def value(self, value: Any, schemas: list[Any], taken: frozenset[int] = frozenset()) -> Any:
        # A ``value`` the ``schemas`` describe, its times written; ``taken`` are the choices of shapes it is in.
        # A choice is judged on what its shapes write, so what lies inside is asked for again: each is read once.
        nodes = self.fields.parts(schemas, chosen=False)
        if not nodes or not isinstance(value, str | Mapping | list):
            return value
        key = (id(value), taken, *map(id, schemas))
        if key not in self._read_values:
            readings = self._readings(value, nodes, taken)
            self._read_values[key] = value, _agreed(value, [self._read(value, reading) for reading in readings])
        return self._read_values[key][1]

    def _read(self, value: Any, nodes: list[dict[str, Any]]) -> Any:
        if isinstance(value, Mapping):
            return {name: self.value(held, self.fields.within(nodes, name)) for name, held in value.items()}
        if isinstance(value, list):
            items = self.fields.within(nodes, 0)
            return [self.value(item, items) for item in value]
        return self.spelled(value, nodes)

    def _readings(self, value: Any, nodes: list[dict[str, Any]], taken: frozenset[int]) -> list[list[dict[str, Any]]]:
        # The ``nodes`` with those of each shape ``value`` may have.
        nodes, apart = self.fields.joined(nodes, self.tells)
        readings = [nodes]
        for choice in (choice for choice in apart if id(choice) not in taken):
            inner = taken | {id(choice)}
            shapes = [
                shape
                for member in self._fitting(value, choice, inner)
                for shape in self._readings(value, self.fields.parts([member], chosen=False), inner)
            ]
            readings = [[*reading, *shape] for reading in readings for shape in shapes]
        return readings

    def _fitting(self, value: Any, choice: list[Any], taken: frozenset[int]) -> list[Any]:
        # The members of a ``choice`` of shapes that ``value`` may have, each judged on the value as it writes it:
        # those it fits, else the one lacking nothing but fields, else those of its type.
        written = [self.value(value, [member], taken) for member in choice]
        if all(each == written[0] for each in written):
            return choice[:1]
        fitting: list[Any] = []
        lacking: list[tuple[tuple[int, int, int], int]] = []
        typed: list[Any] = []
        for place, (member, each) in enumerate(zip(choice, written, strict=True)):
            faults = list(self._validator.evolve(schema=member).iter_errors(each))
            if not faults:
                fitting.append(member)
            elif isinstance(value, Mapping) and all(fault.validator == "required" for fault in faults):
                order = self.fields.shape_order(member, value.keys(), refused=0, missing=len(faults))
                lacking.append((order, place))
            if not any(fault.validator == "type" and not fault.absolute_path for fault in faults):
                typed.append(member)
        return fitting or [choice[place] for _, place in sorted(lacking)[:1]] or typed or choice


def with_times_written(schema: Any, values: Mapping[str, Any], time_zone: str | None) -> dict[str, Any]:
    """The ``values`` of ``schema``'s fields, each time and each date and time in its one spelling, at any depth.

    A date and time without an offset is the clock time of ``time_zone``; where the question names no
    zone it stays as it is, for the format check to refuse. Raises ``ValueError`` for values nested too
    deeply to read.
    """
    if not isinstance(schema, dict) or not _has_times(schema):
        return dict(values)
    try:
        written = form_with_times_written(schema, time_zone)
        return _Times(written, time_zone).value(values, [written])
    except RecursionError as exc:
        raise ValueError("the form's values nest too deeply to read") from exc


type _Write = Callable[[Any], Any]


def _values_written(values: list[Any], write: _Write) -> list[Any]:
    # The values a list compares a field with, written; two spellings of one time become one value.
    written = [write(value) for value in values]
    if written == values:
        return values
    return [value for place, value in enumerate(written) if value not in written[:place]]


def _choices_written(choices: list[dict[str, Any]], keys: tuple[str, str], write: _Write) -> list[dict[str, Any]]:
    # ``choices`` with the value of each written, ``keys`` naming its value and its name. One that changes and
    # has no name is named as it was listed; of a time listed in two spellings the first choice stands.
    value_key, name_key = keys
    written: dict[str, dict[str, Any]] = {}
    changed = False
    for choice in choices:
        listed = choice[value_key]
        value = write(listed)
        if value != listed:
            changed = True
            choice = {**choice, value_key: value, name_key: choice.get(name_key) or listed}
        written.setdefault(value, choice)
    return list(written.values()) if changed else choices


def _list_written(node: dict[str, Any], write: _Write, *, by_name: bool) -> dict[str, Any]:
    # A schema ``node`` with the values it lists written, and named as they were listed where ``by_name``.
    keys = ("const", "title")
    if named_choices(node) is not None:
        named = _choices_written(node["oneOf"], keys, write)
        return node if named is node["oneOf"] else {**node, "oneOf": named}
    if "const" in node and (const := write(node["const"])) != node["const"]:
        return {**node, "const": const}
    enum = node.get("enum")
    if not isinstance(enum, list):
        return node
    values = _values_written(enum, write)
    if values is enum:
        return node
    if not by_name or node.get("type") != "string" or "oneOf" in node or not all(isinstance(c, str) for c in enum):
        return {**node, "enum": values}
    named = _choices_written([{"const": choice} for choice in enum], keys, write)
    return {**{key: value for key, value in node.items() if key != "enum"}, "oneOf": named}


type _Edits = Iterator[tuple[dict[str, Any], dict[str, Any]]]


def _lists(times: _Times, nodes: list[dict[str, Any]]) -> _Edits:
    # Versions of JSON Schema before draft-06 know no ``const`` to name a choice by.
    by_name = "const" in times.fields.dialect.VALIDATORS
    for node in nodes:
        yield node, _list_written(node, lambda value: times.spelled(value, nodes), by_name=by_name)


def _defaults(times: _Times, nodes: list[dict[str, Any]]) -> _Edits:
    for node in nodes:
        if "default" in node:
            default = times.value(node["default"], nodes)
            yield node, node if default == node["default"] else {**node, "default": default}


def _conditions(times: _Times, nodes: list[dict[str, Any]]) -> _Edits:
    # A condition compares a field of its own group.
    for prop in (prop for node in nodes for prop in fields_of(node).values()):
        predicate = prop.get("visibleWhen") if isinstance(prop, dict) else None
        if not isinstance(predicate, Mapping) or not isinstance(predicate.get("field"), str):
            continue
        compared = times.fields.within(nodes, predicate["field"])
        written = dict(predicate)
        if "equals" in predicate:
            written["equals"] = times.value(predicate["equals"], compared)
        if isinstance(predicate.get("in"), list):
            written["in"] = _values_written(predicate["in"], lambda value, by=compared: times.value(value, by))
        yield prop, prop if written == predicate else {**prop, "visibleWhen": written}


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


def form_with_times_written(schema: dict[str, Any], time_zone: str | None) -> dict[str, Any]:
    """The form ``schema`` with its own times, at any depth, in the spelling an answer's are written in.

    Those are the choices and the ``default`` of a time or a date and time field, and the values a
    ``visibleWhen`` compares such a field of its group with. A choice whose spelling changes is still named
    as it was listed, and of a time listed in two spellings the first choice stands. A schema two fields
    share by a ``$ref`` is written where it is a time in both. The schema itself is returned when nothing
    changes. Raises ``ValueError`` for a schema whose references or rules do not hold where its times are read,
    or one nested too deeply.
    """
    try:
        return _form_written(schema, time_zone) if _has_times(schema) else schema
    except RecursionError as exc:
        check_plain_json(schema, subject="form schema")  # one that holds itself is named as that
        raise ValueError("form schema nests too deeply to check") from exc


def _form_written(schema: dict[str, Any], time_zone: str | None) -> dict[str, Any]:
    for edited in (_lists, _defaults, _conditions):
        times = _Times(schema, time_zone)
        edits: dict[int, dict[str, Any]] = {}
        for nodes in times.fields.positions(times.tells):
            for node, written in edited(times, nodes):
                edits[id(node)] = written if edits.get(id(node), written) == written else node
        schema = _replaced(schema, edits)
    return schema


def options_with_times_written(
    schema: Any, options: Mapping[str, list[dict[str, Any]]], time_zone: str | None
) -> dict[str, list[dict[str, Any]]]:
    """The choice lists sent beside ``schema``, by field, written as :func:`form_with_times_written` writes its own."""
    if not isinstance(schema, dict) or not _has_times(schema):
        return dict(options)
    times = _Times(schema, time_zone)
    root = times.fields.parts([schema], chosen=False)
    written: dict[str, list[dict[str, Any]]] = {}
    for name, sent in options.items():
        field = times.fields.within(root, name)
        items = times.fields.within(times.fields.parts(field, chosen=False), 0)
        written[name] = _choices_written(
            sent, ("value", "label"), lambda value, by=items or field: times.value(value, by)
        )
    return written
