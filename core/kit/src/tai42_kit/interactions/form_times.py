"""The one spelling of a form's times: an hour of two digits, and an instant with its offset.

A time is written so at every depth of a form, by the schemas that describe it. Where they leave open whether
a value is a time or a text, it stays as it is.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from functools import partial
from typing import Any
from zoneinfo import ZoneInfo

from tai42_contract.interactions.models.form_choices import named_choices

from tai42_kit.interactions.form_fields import Shape, fields_of, holds
from tai42_kit.interactions.form_values import ReadValues
from tai42_kit.interactions.form_vocabulary import TYPED_TIME_PATTERN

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


def _names_a_time(node: dict[str, Any]) -> bool:
    return node.get("format") in ("time", "date-time")


class _Times(ReadValues):
    # Writes the times of a form's values.

    def __init__(self, root: dict[str, Any], time_zone: str | None) -> None:
        super().__init__(root, _names_a_time)
        self._time_zone = time_zone

    def text(self, value: Any, nodes: list[dict[str, Any]]) -> Any:
        # In its one spelling where the ``nodes`` name the format of a time alone.
        formats = [node["format"] for node in nodes if "format" in node]
        if not isinstance(value, str) or not formats or any(each != formats[0] for each in formats):
            return value
        if formats[0] == "time":
            return written_time(value)
        return written_date_time(value, self._time_zone) if formats[0] == "date-time" else value


def with_times_written(schema: Any, values: Mapping[str, Any], time_zone: str | None) -> dict[str, Any]:
    """The ``values`` of ``schema``'s fields, each time and each date and time in its one spelling, at any depth.

    A date and time without an offset is the clock time of ``time_zone``; where the question names no
    zone it stays as it is, for the format check to refuse. Raises ``ValueError`` for values nested too
    deeply to read.
    """
    if not isinstance(schema, dict) or not holds(schema, _names_a_time):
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


def _lists(times: _Times, shape: Shape) -> _Edits:
    # Versions of JSON Schema before draft-06 know no ``const`` to name a choice by.
    by_name = "const" in times.dialect.VALIDATORS
    for node in shape.nodes:
        yield node, _list_written(node, lambda value: times.text(value, shape.nodes), by_name=by_name)


def _defaults(times: _Times, shape: Shape) -> _Edits:
    for node in shape.nodes:
        if "default" in node:
            default = times.value(node["default"], shape.nodes)
            yield node, node if default == node["default"] else {**node, "default": default}


def _conditions(times: _Times, shape: Shape) -> _Edits:
    # A condition compares a field of its own group.
    for prop in (prop for node in shape.nodes for prop in fields_of(node).values()):
        predicate = prop.get("visibleWhen") if isinstance(prop, dict) else None
        if not isinstance(predicate, Mapping) or not isinstance(predicate.get("field"), str):
            continue
        compared = times.within(shape.nodes, predicate["field"]) or times.within(shape.beside, predicate["field"])
        written = dict(predicate)
        if "equals" in predicate:
            written["equals"] = times.value(predicate["equals"], compared)
        if isinstance(predicate.get("in"), list):
            written["in"] = _values_written(predicate["in"], lambda value, by=compared: times.value(value, by))
        yield prop, prop if written == predicate else {**prop, "visibleWhen": written}


def form_with_times_written(schema: dict[str, Any], time_zone: str | None) -> dict[str, Any]:
    """The form ``schema`` with its own times, at any depth, in the spelling an answer's are written in.

    Those are the choices and the ``default`` of a time or a date and time field, and the values a
    ``visibleWhen`` compares such a field of its group with. A choice whose spelling changes is still named
    as it was listed, and of a time listed in two spellings the first choice stands. A schema two fields
    share by a ``$ref`` is written where it is a time in both. The schema itself is returned when nothing
    changes. Raises ``ValueError`` for a schema whose references or rules do not hold where its times are read,
    or one nested too deeply.
    """
    if not holds(schema, _names_a_time):
        return schema
    for edited in (_lists, _defaults, _conditions):
        schema = (times := _Times(schema, time_zone)).rewritten(partial(edited, times))
    return schema


def options_with_times_written(
    schema: Any, options: Mapping[str, list[dict[str, Any]]], time_zone: str | None
) -> dict[str, list[dict[str, Any]]]:
    """The choice lists sent beside ``schema``, by field, written as :func:`form_with_times_written` writes its own."""
    if not isinstance(schema, dict) or not holds(schema, _names_a_time):
        return dict(options)
    times = _Times(schema, time_zone)
    root = times.parts([schema], chosen=False)
    written: dict[str, list[dict[str, Any]]] = {}
    for name, sent in options.items():
        field = times.within(root, name)
        items = times.within(times.parts(field, chosen=False), 0)
        written[name] = _choices_written(
            sent, ("value", "label"), lambda value, by=items or field: times.value(value, by)
        )
    return written
