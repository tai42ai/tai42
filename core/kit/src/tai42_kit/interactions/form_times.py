"""The one spelling of a form's times: an hour of two digits, and an instant with its offset."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from tai42_contract.interactions.models.form_choices import choice_schema, named_choices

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


def _written(value: Any, field: Mapping[str, Any], time_zone: str | None) -> Any:
    # A value of ``field`` in its one spelling, a list by its items; a value of any other field as it is.
    if isinstance(value, list):
        items = field.get("items")
        return [_written(item, items, time_zone) for item in value] if isinstance(items, Mapping) else value
    if not isinstance(value, str):
        return value
    if field.get("format") == "time":
        return written_time(value)
    if field.get("format") == "date-time":
        return written_date_time(value, time_zone)
    return value


def _fields(schema: Any) -> dict[str, dict[str, Any]]:
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        return {}
    return {name: prop for name, prop in properties.items() if isinstance(prop, dict)}


def with_times_written(schema: Any, values: Mapping[str, Any], time_zone: str | None) -> dict[str, Any]:
    """The ``values`` of ``schema``'s fields, each time and each date and time in its one spelling.

    A date and time without an offset is the clock time of ``time_zone``; where the question names no
    zone it stays as it is, for the format check to refuse.
    """
    fields = _fields(schema)
    return {name: _written(value, fields.get(name, {}), time_zone) for name, value in values.items()}


def _values_written(values: list[Any], field: Mapping[str, Any], time_zone: str | None) -> list[Any]:
    # The values a list compares ``field`` with, written; two spellings of one time become one value.
    written = [_written(value, field, time_zone) for value in values]
    if written == values:
        return values
    return [value for place, value in enumerate(written) if value not in written[:place]]


def _choices_written(
    choices: list[dict[str, Any]], keys: tuple[str, str], field: Mapping[str, Any], time_zone: str | None
) -> list[dict[str, Any]]:
    # ``choices`` with the value of each written, ``keys`` naming its value and its name. One that changes and
    # has no name is named as it was listed; of a time listed in two spellings the first choice stands.
    value_key, name_key = keys
    written: dict[str, dict[str, Any]] = {}
    changed = False
    for choice in choices:
        listed = choice[value_key]
        value = _written(listed, field, time_zone)
        if value != listed:
            changed = True
            choice = {**choice, value_key: value, name_key: choice.get(name_key) or listed}
        written.setdefault(value, choice)
    return list(written.values()) if changed else choices


def _with_list_written(field: dict[str, Any], time_zone: str | None) -> dict[str, Any]:
    # ``field``, the string schema that holds a choice list, with the list written.
    keys = ("const", "title")
    if named_choices(field) is not None:
        named = _choices_written(field["oneOf"], keys, field, time_zone)
        return field if named is field["oneOf"] else {**field, "oneOf": named}
    enum = field.get("enum")
    if not isinstance(enum, list):
        return field
    values = _values_written(enum, field, time_zone)
    if values is enum:
        return field
    if field.get("type") != "string" or "oneOf" in field or not all(isinstance(choice, str) for choice in enum):
        return {**field, "enum": values}
    named = _choices_written([{"const": choice} for choice in enum], keys, field, time_zone)
    return {**{key: value for key, value in field.items() if key != "enum"}, "oneOf": named}


def _with_condition_written(
    prop: dict[str, Any], fields: Mapping[str, dict[str, Any]], time_zone: str | None
) -> dict[str, Any]:
    # ``prop`` with the values its ``visibleWhen`` compares another field with written as that field's.
    predicate = prop.get("visibleWhen")
    if not isinstance(predicate, Mapping) or not isinstance(predicate.get("field"), str):
        return prop
    field = fields.get(predicate["field"], {})
    written = dict(predicate)
    if "equals" in predicate:
        written["equals"] = _written(predicate["equals"], field, time_zone)
    if isinstance(predicate.get("in"), list):
        written["in"] = _values_written(predicate["in"], field, time_zone)
    return prop if written == predicate else {**prop, "visibleWhen": written}


def _with_default_written(prop: dict[str, Any], time_zone: str | None) -> dict[str, Any]:
    default = _written(prop.get("default"), prop, time_zone)
    return prop if default == prop.get("default") else {**prop, "default": default}


def form_with_times_written(schema: dict[str, Any], time_zone: str | None) -> dict[str, Any]:
    """The form ``schema`` with its own times in the spelling an answer's are written in.

    Those are the choices and the ``default`` of a time or a date and time field, and the values a
    ``visibleWhen`` compares such a field with. A choice whose spelling changes is still named as it was
    listed, and of a time listed in two spellings the first choice stands. The schema itself is returned
    when nothing changes.
    """
    fields = _fields(schema)
    changed: dict[str, Any] = {}
    for name, prop in fields.items():
        items = prop.get("items")
        if prop.get("type") == "array" and isinstance(items, dict):
            listed = _with_list_written(items, time_zone)
            written = prop if listed is items else {**prop, "items": listed}
        else:
            written = _with_list_written(prop, time_zone)
        written = _with_condition_written(_with_default_written(written, time_zone), fields, time_zone)
        if written is not prop:
            changed[name] = written
    return {**schema, "properties": {**schema["properties"], **changed}} if changed else schema


def options_with_times_written(
    schema: Any, options: Mapping[str, list[dict[str, Any]]], time_zone: str | None
) -> dict[str, list[dict[str, Any]]]:
    """The choice lists sent beside ``schema``, by field, written as :func:`form_with_times_written` writes its own."""
    fields = _fields(schema)
    written: dict[str, list[dict[str, Any]]] = {}
    for name, sent in options.items():
        field = choice_schema(fields.get(name, {})) or {}
        written[name] = _choices_written(sent, ("value", "label"), field, time_zone)
    return written
