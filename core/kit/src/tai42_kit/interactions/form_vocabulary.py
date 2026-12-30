"""The platform's form vocabulary: the ``visibleWhen`` evaluator, the drawing order, slot text and the form constants.

Every surface that validates, renders or evaluates a channel form reads these names, so a form draws,
orders and hides its fields, places its display elements among them, and writes its display slots'
values, the same way on every channel. A page's elements are its wire dicts: ``{"kind": "field",
"name": ...}`` for a field, a display block's dict for every other ``kind``. The
date-key names and the radio threshold are defined once in the contract and listed here with the rest
of the vocabulary.
"""

from __future__ import annotations

import datetime
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from types import MappingProxyType
from typing import Any, Final, TypeGuard

from tai42_contract.interactions.models.form_choices import RADIO_OPTION_THRESHOLD
from tai42_contract.interactions.models.form_dates import (
    DATE_CONSTRAINT_KEYS,
    FORM_WEEKDAYS,
    TIME_OF_KEY,
    closed_period,
    days_from_today,
)
from tai42_contract.states.ops import json_equal

from tai42_kit.interactions.form_fields import FormShapes, fields_of, holds
from tai42_kit.utils.data.number_text import number_text

__all__ = [
    "DATE_CONSTRAINT_KEYS",
    "FORMAT_PATTERNS",
    "FORM_WEEKDAYS",
    "RADIO_OPTION_THRESHOLD",
    "TIME_OF_KEY",
    "TYPED_TIME_PATTERN",
    "VISIBLE_WHEN_OPS",
    "display_blocks_of",
    "display_slot_text",
    "drawing_order",
    "drawn_number_bounds",
    "element_drawing_order",
    "evaluate_visible_when",
    "field_names_of",
    "hidden_fields",
    "hidden_in_group",
    "is_conditional",
    "range_end_floors",
    "resolve_moving_dates",
]

#: The ``kind`` of a page element that is an input field; every other kind is a display block.
_FIELD_KIND: Final = "field"

#: The ``visibleWhen`` operators; exactly one of them rides a predicate.
VISIBLE_WHEN_OPS: Final = ("equals", "in", "notEmpty")

#: The value shape of each typed string ``format`` a form field may declare, one regex each. Every
#: pattern is anchored (``^``/``$``) and written in the syntax ECMAScript and Python regexes share
#: (``[0-9]`` rather than ``\d``), so a browser's ``new RegExp(pattern).test(value)``, a vendor
#: control's ``pattern`` and the server's ``re.fullmatch`` decide the same shape. ``email`` is one
#: ``@`` between a non-empty local part and a domain with a dot, no whitespace; it names the domain's
#: first dot past its first character, so a text is judged in time proportional to its length. The
#: answer door additionally checks that a ``date``/``time``/``date-time`` names a real calendar value.
FORMAT_PATTERNS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "date": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
        "time": r"^[0-9]{2}:[0-9]{2}(:[0-9]{2})?$",
        "date-time": (
            r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?([Zz]|[+-][0-9]{2}:[0-9]{2})$"
        ),
        "email": r"^[^@\s]+@[^@\s][^@\s.]*\.[^@\s]+$",
    }
)


#: A time as a person may type it: a ``format: time`` value whose hour may have one digit (``9:30``).
TYPED_TIME_PATTERN: Final = r"^[0-9]{1,2}:[0-9]{2}(:[0-9]{2})?$"


def display_slot_text(value: str | int | float | bool) -> str:
    """A display slot's scalar value as the text a surface shows, written as the web widget writes it.

    A string is its own text; a boolean reads ``true`` / ``false``; a number, integer or float, reads as
    the JavaScript number the widget parses it into, written by ``Number.prototype.toString``: the
    shortest digits that round-trip, plain notation from ``1e-6`` up to below ``1e21`` (``10``,
    ``0.00005``) and exponent notation outside it (``1e-7``, ``1e+21``), so a value reads the same on
    every surface whichever numeric type it arrived as. A number with no finite double (``nan``, an
    infinity, an integer past the double range) has no text and raises ``ValueError``.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        try:
            return number_text(float(value))
        except OverflowError as exc:
            raise ValueError(
                f"a display slot number must be finite, got an integer of {value.bit_length()} bits"
            ) from exc
    return number_text(value)


def _numeric(value: Any) -> int | float | None:
    # A JSON-Schema numeric bound; a bool is not one.
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def drawn_number_bounds(prop: Mapping[str, Any]) -> tuple[int | float | None, int | float | None]:
    """The inclusive ``(minimum, maximum)`` a surface draws natively on a number property's control.

    A bound that is absent or not a number reads ``None``. An ``integer`` property's bounds are the
    tightest whole numbers within them (``minimum: 1.5`` reads ``2``, ``maximum: 3.5`` reads ``3``,
    ``1.0`` reads ``1``): a control stepping in whole numbers from its minimum then admits exactly
    the whole numbers the schema admits. ``exclusiveMinimum``/``exclusiveMaximum`` are not drawn.
    """
    low = _numeric(prop.get("minimum"))
    high = _numeric(prop.get("maximum"))
    if prop.get("type") == "integer":
        low = math.ceil(low) if low is not None else None
        high = math.floor(high) if high is not None else None
    return low, high


def _with_periods_written(entries: Any) -> list[Any] | None:
    # An ``unavailableDates`` list with each closed period written as its days, ``None`` when it holds none.
    # An entry the check of the date keys refuses is left in its place, for that check to name.
    if not isinstance(entries, list):
        return None
    written: list[Any] = []
    for entry in entries:
        period = closed_period(entry)
        if period is None or period[1] < period[0]:
            written.append(entry)
        else:
            days = range(period[0].toordinal(), period[1].toordinal() + 1)
            written.extend(datetime.date.fromordinal(day).isoformat() for day in days)
    return None if written == entries else written


def _with_dates_written(node: dict[str, Any], today: datetime.date) -> dict[str, Any]:
    moving = {key: days for key in ("minDate", "maxDate") if (days := days_from_today(node.get(key))) is not None}
    written: dict[str, Any] = {key: (today + datetime.timedelta(days=days)).isoformat() for key, days in moving.items()}
    closed = _with_periods_written(node.get("unavailableDates"))
    if closed is not None:
        written["unavailableDates"] = closed
    return {**node, **written} if written else node


def resolve_moving_dates(schema: dict[str, Any], today: datetime.date) -> dict[str, Any]:
    """The form ``schema`` with each moving ``minDate``/``maxDate`` and each closed period written as plain dates.

    That holds for a field at any depth. A moving date is counted from ``today``; a from-to entry of
    ``unavailableDates`` becomes its days, both ends included. The schema itself is returned when no field
    carries either. Two bounds that cross once written are left to the check of the date keys, which a
    resolved schema passes again.
    """
    if not holds(schema, lambda node: _with_dates_written(node, today) is not node):
        return schema
    fields = FormShapes(schema, lambda _: False)
    return fields.rewritten(lambda shape: ((node, _with_dates_written(node, today)) for node in shape.nodes))


def _written_date(value: Any) -> str | None:
    # A ``format: date`` value that names a real calendar day, else None.
    if not isinstance(value, str) or re.fullmatch(FORMAT_PATTERNS["date"], value) is None:
        return None
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return None
    return value


def range_end_floors(properties: Mapping[str, Any], values: Mapping[str, Any]) -> dict[str, str]:
    """The lower bound each date-range END draws from its START's current value, by END name.

    An END (a ``format: date`` property whose ``rangeStart`` names a declared ``format: date``
    property) gets an entry while its START is shown for ``values`` and holds a real calendar date,
    and its own ``minDate`` is absent or earlier than that date: the entry is the START's date, so
    the END's date control draws no day before the START. The bound shapes only what a surface
    draws; the answer's check keeps reading the declared schema and judges the order itself.
    """
    hidden = hidden_fields(properties, values)
    floors: dict[str, str] = {}
    for name, end in properties.items():
        if not isinstance(end, Mapping) or end.get("format") != "date":
            continue
        start_name = end.get("rangeStart")
        if not isinstance(start_name, str) or start_name in hidden:
            continue
        start = properties.get(start_name)
        if not isinstance(start, Mapping) or start.get("format") != "date":
            continue
        date = _written_date(values.get(start_name))
        own_min = end.get("minDate")
        if date is not None and not (isinstance(own_min, str) and own_min >= date):
            floors[str(name)] = date
    return floors


def evaluate_visible_when(predicate: Mapping[str, Any], values: Mapping[str, Any]) -> bool:
    """Whether a property with ``predicate`` is VISIBLE given the submitted ``values``.

    ``equals`` is visible iff the controlling field equals the given value; ``in`` iff its
    value is one of the given list; ``notEmpty`` iff its value is present and not an empty
    string / list / object. Values compare as JSON: a boolean equals only a boolean, never ``1``
    or ``0``. An absent controlling value reads as unset (``None``).
    """
    controlling = values.get(predicate["field"])
    if "equals" in predicate:
        return json_equal(controlling, predicate["equals"])
    if "in" in predicate:
        return any(json_equal(controlling, one) for one in predicate["in"])
    # notEmpty
    return controlling not in (None, "", [], {})


def _is_visible_when(predicate: Any) -> TypeGuard[Mapping[str, Any]]:
    # Whether ``predicate`` names a field and carries exactly one test of it.
    return (
        isinstance(predicate, Mapping)
        and isinstance(predicate.get("field"), str)
        and sum(op in predicate for op in VISIBLE_WHEN_OPS) == 1
        and isinstance(predicate.get("in", []), list)
    )


def is_conditional(node: Mapping[str, Any]) -> bool:
    """Whether a schema ``node`` states a ``visibleWhen``."""
    return "visibleWhen" in node


def hidden_fields(properties: Mapping[str, Any], values: Mapping[str, Any]) -> set[str]:
    """The ``properties`` of one group HIDDEN for its ``values``.

    A property is hidden when its ``visibleWhen`` predicate does not hold for the values as they
    stand, or when the property the predicate names is itself hidden. One with no predicate, or with
    a predicate that does not name a field and exactly one test, is always visible.
    """
    return _hidden([properties], values)


def hidden_in_group(nodes: Iterable[dict[str, Any]], values: Mapping[str, Any]) -> set[str]:
    """The fields HIDDEN for the ``values`` of one group that the schema ``nodes`` describe together.

    The nodes are judged as the one group they join (:func:`hidden_fields`); a field several of them
    declare is hidden where any one's predicate hides it.
    """
    return _hidden(map(fields_of, nodes), values)


def _hidden(declared: Iterable[Mapping[str, Any]], values: Mapping[str, Any]) -> set[str]:
    # The fields hidden of the one group whose properties are ``declared`` in one or more parts.
    hidden: set[str] = set()
    controlled: list[tuple[str, str]] = []
    for name, prop in (field for properties in declared for field in properties.items()):
        if not isinstance(prop, Mapping):
            continue
        predicate = prop.get("visibleWhen")
        if not _is_visible_when(predicate):
            continue
        if evaluate_visible_when(predicate, values):
            controlled.append((str(name), predicate["field"]))
        else:
            hidden.add(str(name))
    while newly := {name for name, controller in controlled if controller in hidden and name not in hidden}:
        hidden |= newly
    return hidden


def _is_field(element: Mapping[str, Any]) -> bool:
    return element.get("kind") == _FIELD_KIND


def field_names_of(elements: Sequence[Mapping[str, Any]]) -> list[str]:
    """The names of a page's field elements, in page order."""
    return [str(element["name"]) for element in elements if _is_field(element)]


def display_blocks_of[E: Mapping[str, Any]](elements: Sequence[E]) -> list[E]:
    """A page's display elements, in page order."""
    return [element for element in elements if not _is_field(element)]


def element_drawing_order[E: Mapping[str, Any]](elements: Sequence[E], properties: Mapping[str, Any]) -> list[E]:
    """A page's ``elements`` in drawing order: each ``timeOf`` time's field moved right after its date's.

    A field element's time moves only when the date it points at is a field element of the page and
    does not itself point at another listed field; any other time (its date not listed, a chain of
    times, a cycle) keeps its place. Every other element, display elements included, keeps its
    relative place, so a display element declared between a date and its time draws after the time.
    Every element appears exactly once. Pure and idempotent, so every walker that orders the same
    page draws it the same way.
    """
    listed = set(field_names_of(elements))
    target_of: dict[str, str] = {}
    for name in listed:
        prop = properties.get(name)
        date_name = prop.get(TIME_OF_KEY) if isinstance(prop, Mapping) else None
        if isinstance(date_name, str) and date_name != name and date_name in listed:
            target_of[name] = date_name
    times_of: dict[str, list[E]] = {}
    for element in elements:
        date_name = target_of.get(element["name"]) if _is_field(element) else None
        if date_name is not None and date_name not in target_of:
            times_of.setdefault(date_name, []).append(element)
    moved = {id(time) for times in times_of.values() for time in times}
    ordered: list[E] = []
    for element in elements:
        if id(element) in moved:
            continue
        ordered.append(element)
        if _is_field(element):
            ordered.extend(times_of.get(element["name"], ()))
    return ordered


def drawing_order(names: list[str], properties: Mapping[str, Any]) -> list[str]:
    """``names`` in drawing order: :func:`element_drawing_order` over a page of field elements only.

    ``names`` is a list of fields with no display elements among them — every property of a
    page-less form, or a readback — in their given order.
    """
    return field_names_of(element_drawing_order([{"kind": _FIELD_KIND, "name": name} for name in names], properties))
