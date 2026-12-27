"""The rules a submitted form answer is judged by on top of its JSON schema.

Two answer-time rules live here. :func:`effective_answer_schema` shapes the stored schema
for one send: the per-send option lists replace the published ``enum`` and a reaction-fed
choice is checked by type alone. :func:`date_constraint_errors` (and its first-item
sentence, :func:`date_constraint_mismatch`) judges the submitted dates against the
platform date-constraint keys a date property carries -- ``minDate``/``maxDate``,
``unavailableDates``, and a ``rangeStart`` pair's order and ``minDays``/``maxDays`` span,
a same-date pair ordered by its ``timeOf`` times. The keys themselves, and their
build-time rules, are defined by :mod:`~tai42_skeleton.interactions.form_schema`.
"""

from __future__ import annotations

import datetime
import re
from collections.abc import Collection, Iterator
from typing import Any

import jsonschema
from tai42_contract.interactions.models import FormShapeKind, choice_schema, named_choices
from tai42_kit.interactions.form_vocabulary import FORM_WEEKDAYS, FORMAT_PATTERNS

from tai42_skeleton.interactions.form_schema import form_schema_validator, paired_time
from tai42_skeleton.interactions.form_shape_words import shape_sentence

# The two formats that carry a real calendar date, so date constraints (bounds,
# unavailable days, a range pairing) apply to them.
_DATE_FORMATS = ("date", "date-time")

_DATE_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")
_DATE_TIME_RE = re.compile(FORMAT_PATTERNS["date-time"])
_TIME_RE = re.compile(FORMAT_PATTERNS["time"])


def _is_iso_date(value: Any) -> bool:
    """A ``YYYY-MM-DD`` (zero-padded) string naming a real calendar date."""
    if not isinstance(value, str) or not _DATE_RE.match(value):
        return False
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _prop_is_date(prop: dict[str, Any]) -> bool:
    """Whether ``prop`` is a date-carrying property (a ``string`` with a date ``format``)."""
    return prop.get("type") == "string" and prop.get("format") in _DATE_FORMATS


def _answer_date(value: Any) -> datetime.date | None:
    """The calendar date a submitted date/date-time answer names, or ``None`` when it is not one.

    A ``YYYY-MM-DD`` value yields that date; an RFC 3339 ``date-time`` yields its date part
    (compared against the ``YYYY-MM-DD`` bounds on the date part). The order and span of a range
    of two ``date-time`` ends read the instants in the START's offset instead (:func:`_range_error`).
    """
    if not isinstance(value, str):
        return None
    if _is_iso_date(value):
        return datetime.date.fromisoformat(value)
    try:
        return datetime.datetime.fromisoformat(value.upper()).date()
    except ValueError:
        return None


def _answer_instant(value: Any) -> datetime.datetime | None:
    """The offset-aware instant a submitted RFC 3339 ``date-time`` names, or ``None`` when it is not one."""
    if not isinstance(value, str) or not _DATE_TIME_RE.match(value):
        return None
    try:
        return datetime.datetime.fromisoformat(value.upper())
    except ValueError:
        return None


def _answer_time(value: Any) -> datetime.time | None:
    """The wall-clock time a submitted ``HH:MM[:SS]`` value names, or ``None`` when it is not one."""
    if not isinstance(value, str) or not _TIME_RE.match(value):
        return None
    try:
        return datetime.time.fromisoformat(value)
    except ValueError:
        return None


#: One broken date constraint: the date field, the constraint's kind and the bound it names.
DateConstraintError = tuple[str, FormShapeKind, dict[str, Any]]


def _date_bounds_error(prop: dict[str, Any], the_date: datetime.date) -> tuple[FormShapeKind, dict[str, Any]] | None:
    # The kind and bound of a date outside this property's min/max or on an unavailable day, else None.
    minimum = prop.get("minDate")
    if isinstance(minimum, str) and the_date < datetime.date.fromisoformat(minimum):
        return FormShapeKind.MIN_DATE, {"minDate": minimum}
    maximum = prop.get("maxDate")
    if isinstance(maximum, str) and the_date > datetime.date.fromisoformat(maximum):
        return FormShapeKind.MAX_DATE, {"maxDate": maximum}
    unavailable = prop.get("unavailableDates")
    if isinstance(unavailable, list):
        weekday = FORM_WEEKDAYS[the_date.weekday()]
        iso = the_date.isoformat()
        for entry in unavailable:
            if isinstance(entry, str) and (entry == iso or entry.lower() == weekday):
                return FormShapeKind.DATE_UNAVAILABLE, {"date": iso}
    return None


def _span_error(prop: dict[str, Any], span: int) -> tuple[FormShapeKind, dict[str, Any]] | None:
    # The kind and bounds of an inclusive day-count outside ``minDays``/``maxDays``, else None.
    minimum_days = prop.get("minDays")
    maximum_days = prop.get("maxDays")
    too_short = isinstance(minimum_days, int) and span < minimum_days
    too_long = isinstance(maximum_days, int) and span > maximum_days
    if not (too_short or too_long):
        return None
    bounds = {key: prop[key] for key in ("minDays", "maxDays") if isinstance(prop.get(key), int)}
    return FormShapeKind.RANGE_SPAN, {**bounds, "days": span}


def _instant_range_error(
    prop: dict[str, Any], start_name: str, start_value: Any, end_value: Any
) -> tuple[FormShapeKind, dict[str, Any]] | None:
    # A range of two ``date-time`` ends, judged in one frame, the START's offset: the END instant
    # before the START instant breaks the order, and the span counts the calendar days between the
    # two dates read in that offset (so an in-order range always spans at least one day). The days are
    # counted from the START's midnight: an END at the calendar's edge has no date in that offset.
    start_at = _answer_instant(start_value)
    end_at = _answer_instant(end_value)
    if start_at is None or end_at is None:
        return None
    days = (end_at - start_at.replace(hour=0, minute=0, second=0, microsecond=0)).days
    if end_at < start_at:
        return FormShapeKind.RANGE_ORDER, {"rangeStart": start_name, "by": "date" if days < 0 else "time"}
    return _span_error(prop, days + 1)


def _range_error(
    name: str, prop: dict[str, Any], answer: dict[str, Any], properties: dict[str, Any]
) -> DateConstraintError | None:
    # The broken order or span of a range END field ``name``, else None (no range, or within bounds).
    # A pair of two ``date-time`` ends is judged by instant; any other pair by each value's written
    # date, its span counted in days. Two ``date`` ends on one date that each carry a readable
    # ``timeOf`` time are then ordered by those times, the error keyed to the END's time.
    start_name = prop.get("rangeStart")
    if not (isinstance(start_name, str) and start_name):
        return None
    start_prop = properties.get(start_name)
    start_format = start_prop.get("format") if isinstance(start_prop, dict) else None
    if prop.get("format") == "date-time" and start_format == "date-time":
        error = _instant_range_error(prop, start_name, answer.get(start_name), answer.get(name))
        return (name, *error) if error is not None else None
    start_date = _answer_date(answer.get(start_name))
    end_date = _answer_date(answer.get(name))
    if start_date is None or end_date is None:
        return None
    if end_date < start_date:
        return name, FormShapeKind.RANGE_ORDER, {"rangeStart": start_name, "by": "date"}
    if end_date == start_date:
        time_error = _time_order_error(name, start_name, answer, properties)
        if time_error is not None:
            return time_error
    error = _span_error(prop, (end_date - start_date).days + 1)
    return (name, *error) if error is not None else None


def _time_order_error(
    end_name: str, start_name: str, answer: dict[str, Any], properties: dict[str, Any]
) -> DateConstraintError | None:
    # A same-date range whose END time is before its START time, keyed to the END's time; None when
    # either end has no paired time, or a time is absent or not a readable ``HH:MM[:SS]`` (the
    # dates alone decide then; the time's own ``format`` check refuses an unreadable value).
    start_time_name = paired_time(start_name, properties)
    end_time_name = paired_time(end_name, properties)
    if start_time_name is None or end_time_name is None:
        return None
    start_time = _answer_time(answer.get(start_time_name))
    end_time = _answer_time(answer.get(end_time_name))
    if start_time is None or end_time is None or end_time >= start_time:
        return None
    return end_time_name, FormShapeKind.RANGE_ORDER, {"rangeStart": start_name, "by": "time"}


def date_constraint_errors(schema: dict[str, Any], answer: dict[str, Any]) -> Iterator[DateConstraintError]:
    """Yield every date field of ``answer`` that breaks a platform date constraint, in schema order.

    For each date property present in the answer: the value must fall within its
    ``minDate``/``maxDate`` (inclusive) and off its ``unavailableDates``. For a range END
    field (one declaring ``rangeStart``) the end must be on or after its start and the
    inclusive day-count between them within ``minDays``/``maxDays``. Two ``date-time`` ends are
    ordered by instant (``by: "time"`` when they share a date in the START's offset); two ``date``
    ends on one date are ordered by their ``timeOf`` times when both are given, and that error is
    keyed to the END's time field (``by: "time"``). A value that is not a date
    is left to the schema's own ``format`` check. Each item is ``(field, kind, params)`` — the
    first broken constraint of that field, its :class:`FormShapeKind` and the bound it names.
    """
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return
    for name, prop in properties.items():
        if not isinstance(prop, dict) or not _prop_is_date(prop):
            continue
        key = str(name)
        the_date = _answer_date(answer.get(key))
        if the_date is None:
            continue
        bounds = _date_bounds_error(prop, the_date)
        if bounds is not None:
            yield key, bounds[0], bounds[1]
            continue
        error = _range_error(key, prop, answer, properties)
        if error is not None:
            yield error


def date_constraint_mismatch(schema: dict[str, Any], answer: dict[str, Any]) -> tuple[str, str] | None:
    """The first date field of ``answer`` that breaks a platform date constraint, as ``(message, field)``.

    The first item of :func:`date_constraint_errors`, with the platform's plain sentence for its
    kind (:func:`~tai42_skeleton.interactions.form_shape_words.shape_sentence`); ``None`` when every
    date field holds.
    """
    for field, kind, params in date_constraint_errors(schema, answer):
        return shape_sentence(kind, params), field
    return None


def send_options(data: Any) -> dict[str, Any]:
    """The per-send option lists of a stored :class:`FormData` dump, by field."""
    options = data.get("options") if isinstance(data, dict) else None
    return options if isinstance(options, dict) else {}


def required_names(schema: dict[str, Any], properties: dict[str, Any]) -> list[str]:
    """The required fields: the names ``schema`` lists, and in draft-03 each property that says so itself."""
    listed = schema.get("required")
    on_property = [name for name, prop in properties.items() if isinstance(prop, dict) and prop.get("required") is True]
    return [str(name) for name in [*(listed if isinstance(listed, list) else []), *on_property]]


def _with_keywords(field: dict[str, Any], keywords: dict[str, Any], conjunction: str) -> dict[str, Any]:
    # ``field`` judged by ``keywords`` too. Versions before 2019-09 ignore every keyword beside a
    # ``$ref``, so a field holding one is joined with them instead.
    if "$ref" in field:
        return {conjunction: [field, keywords]}
    return {**field, **keywords}


def _in_own_choice_list(fault: jsonschema.ValidationError) -> bool:
    # Whether ``fault`` comes from the choice list written as the field's own: on its property, on a
    # list's ``items``, or joined to either. A fault's path never names the references it went through.
    # Any other place that limits the field, such as a condition over the whole answer, is another rule.
    root, *rest = fault.absolute_schema_path
    return root == "properties" and all(
        isinstance(step, int) or step in ("items", "allOf", "extends", "enum", "oneOf") for step in rest[1:]
    )


def is_choice_list_fault(fault: jsonschema.ValidationError) -> bool:
    """Whether ``fault`` is of a value outside a choice list, an ``enum`` or a ``oneOf`` that names its choices."""
    if fault.validator == "oneOf":
        return named_choices({"oneOf": fault.validator_value}) is not None
    return fault.validator == "enum"


def is_replaced_choice_fault(fault: jsonschema.ValidationError, data: Any, choices: Collection[str]) -> bool:
    """Whether ``fault`` is of a field's own choice list, on a field whose list the send or a reaction replaced.

    :func:`effective_answer_schema` replaces a list written on the field; one the field reaches by
    reference may be shared with other fields, so it stays in the schema and its faults are told here.
    A choice list another rule of the form lays on the field is not replaced: its faults stand.
    """
    if not is_choice_list_fault(fault) or not fault.absolute_path or not _in_own_choice_list(fault):
        return False
    field = fault.absolute_path[0]
    if field in choices:
        return True
    options = send_options(data).get(str(field))
    return bool(options) and fault.validator_value != [option["value"] for option in options]


def _judged_by_values(prop: Any) -> Any:
    # A field whose choices are named, judged by their values as an ``enum`` is: a version of JSON
    # Schema without ``const`` would read every member of the ``oneOf`` as admitting anything.
    schema = choice_schema(prop) if isinstance(prop, dict) else None
    named = named_choices(schema) if schema is not None and "enum" not in schema else None
    if schema is None or named is None:
        return prop
    judged = {key: value for key, value in schema.items() if key != "oneOf"}
    judged["enum"] = [choice.value for choice in named]
    return {**prop, "items": judged} if prop.get("type") == "array" else judged


def effective_answer_schema(schema: dict[str, Any], data: Any, choices: Any = ()) -> dict[str, Any]:
    """Return ``schema`` shaped for answer validation: per-send option lists applied, reaction-fed choices typed-only.

    A list of named choices (a ``oneOf`` of consts) is judged by its values. A per-send list
    replaces the declared one for one send, so a submitted value is
    judged against the choices the human was actually shown — EXCEPT for a field named in
    ``choices`` (a reaction may have replaced its list while the form was open): such a
    field has its ``enum`` OMITTED entirely so only its TYPE is checked, membership being
    the consumer's at the ``submitted`` event. ``data`` is the stored :class:`FormData`
    dump (or ``None``); ``choices`` is the reaction-fed-choice field names. Non-mutating
    (shallow copies only).
    """
    options = send_options(data)
    choice_set = {str(name) for name in (choices or ())}
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return schema
    new_properties = {name: _judged_by_values(prop) for name, prop in properties.items()}
    if not options and not choice_set and all(new_properties[name] is prop for name, prop in properties.items()):
        return schema
    conjunction = "extends" if form_schema_validator(schema) is jsonschema.Draft3Validator else "allOf"
    for name, option_list in options.items():
        if name in choice_set:
            # A reaction-fed choice: the send-time list is not stamped (the reaction may
            # replace it); membership is checked by the consumer at submit, not here.
            continue
        prop = new_properties.get(name)
        if not isinstance(prop, dict):
            continue
        enum = [option["value"] for option in option_list]
        if prop.get("type") == "array":
            # An array property carries its choices on ``items``, not the array itself:
            # placing the ``enum`` on the array would demand the whole submitted list
            # equal one option, rejecting every real multi-select answer.
            items = prop.get("items")
            items = items if isinstance(items, dict) else {}
            offered = {"items": _with_keywords(items, {"enum": enum}, conjunction)}
        else:
            offered = {"enum": enum}
        new_properties[name] = _with_keywords(prop, offered, conjunction)
    for name in choice_set:
        prop = new_properties.get(name)
        if not isinstance(prop, dict):
            continue
        stripped = {key: value for key, value in prop.items() if key != "enum"}
        if stripped.get("type") == "array" and isinstance(stripped.get("items"), dict):
            stripped = {**stripped, "items": {k: v for k, v in stripped["items"].items() if k != "enum"}}
        new_properties[name] = stripped
    return {**schema, "properties": new_properties}
