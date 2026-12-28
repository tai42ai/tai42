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
from tai42_contract.interactions.models import FormShapeKind, named_choices
from tai42_kit.interactions.form_fields import (
    FormFields,
    FormShapes,
    Shape,
    fields_of,
    holds,
    statements,
    with_words,
)
from tai42_kit.interactions.form_values import FormValues
from tai42_kit.interactions.form_vocabulary import DATE_CONSTRAINT_KEYS, FORM_WEEKDAYS, FORMAT_PATTERNS, hidden_fields

from tai42_skeleton.interactions.form_schema import form_schema_validator, paired_time
from tai42_skeleton.interactions.form_shape_words import shape_sentence

# The two formats that carry a real calendar date, so date constraints (bounds,
# unavailable days, a range pairing) apply to them.
_DATE_FORMATS = ("date", "date-time")

# The keys an answer's dates are judged by.
_DATE_RULE_KEYS = frozenset(DATE_CONSTRAINT_KEYS)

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


#: One broken date constraint: the field it is keyed to, the constraint's kind and the bound it names.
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


def _has_date_rule(node: dict[str, Any]) -> bool:
    return not _DATE_RULE_KEYS.isdisjoint(node)


type _Refusal = tuple[tuple[str | int, ...], FormShapeKind, dict[str, Any]]


class _DateRules:
    # Judges the dates of an answer, group by group.

    def __init__(self, schema: dict[str, Any]) -> None:
        self._fields = FormValues(schema, _has_date_rule)

    def errors(self, value: Any, came: Any, schemas: list[Any], beside: list[Any]) -> list[_Refusal]:
        # The constraints a ``value`` the ``schemas`` describe breaks, each with its place in the value. ``came`` is
        # the value with the fields it hides, None where none is hidden.
        reading = self._fields.reading(value, schemas, beside, came=came)
        return self._fields.refused(value, reading, lambda _, shape: self._refuse(value, came, shape))

    def _refuse(self, value: Any, came: Any, shape: Shape) -> list[_Refusal]:
        if isinstance(value, dict):
            # A field hidden under any shape the group may have is not asked, so none judges it.
            described = [*shape.nodes, *shape.beside]
            hidden = {name for node in described for name in hidden_fields(fields_of(node), came)} if came else set()
            return self._group_errors({name: value[name] for name in value if name not in hidden}, came, shape)
        if isinstance(value, list):
            items = (
                (place, self.errors(item, came and came[place], *self._inside(shape, place)))
                for place, item in enumerate(value)
            )
            return [((place, *inner), kind, params) for place, found in items for inner, kind, params in found]
        the_date = _answer_date(value)
        if the_date is None:
            return []
        bounds = (_date_bounds_error(way, the_date) for way in _stated(shape) if _prop_is_date(way))
        return [((), *error) for error in bounds if error is not None][:1]

    def _inside(self, shape: Shape, step: str | int) -> tuple[list[Any], list[Any]]:
        # The schemas of what stands at ``step`` of a value of ``shape``, and those beside it.
        return self._fields.within(shape.nodes, step), self._fields.within(shape.beside, step)

    def _group_errors(self, group: dict[str, Any], came: Any, shape: Shape) -> list[_Refusal]:
        declared = dict.fromkeys(name for node in shape.nodes for name in fields_of(node) if name in group)
        names = [*declared, *(name for name in group if name not in declared)]
        given = {name: came and came[name] for name in names}
        properties = {name: self._first_stated(group[name], given[name], *self._inside(shape, name)) for name in names}

        def refuse_range(name: str, end: Shape) -> list[_Refusal]:
            ranges = (_range_error(name, way, group, properties) for way in _stated(end) if _prop_is_date(way))
            broken: list[_Refusal] = [((field,), kind, params) for field, kind, params in filter(None, ranges)]
            return broken[:1]

        errors: list[_Refusal] = []
        for name in names:
            described = self._inside(shape, name)
            inner = self.errors(group[name], given[name], *described)
            if inner:
                errors.extend(((name, *place), kind, params) for place, kind, params in inner)
                continue
            reading = self._fields.reading(group[name], *described, came=given[name])
            errors.extend(self._fields.refused(group[name], reading, lambda _, end, name=name: refuse_range(name, end)))
        return errors

    def _first_stated(self, value: Any, came: Any, schemas: list[Any], beside: list[Any]) -> dict[str, Any]:
        # The field that holds ``value`` as it is first stated, by what stands beside it where nothing else does.
        reading = self._fields.reading(value, schemas or beside, beside, came=came)
        return next(iter(_stated(reading.shape)), {})


def _stated(shape: Shape) -> list[dict[str, Any]]:
    # The ways the ``shape`` of a value states it.
    return [with_words(way, shape.beside) for way in statements(shape.nodes)]


def date_refusals(
    schema: dict[str, Any], answer: dict[str, Any], *, came: dict[str, Any] | None = None
) -> list[_Refusal]:
    """Every platform date constraint ``answer`` breaks, in schema order, as ``(place, kind, params)``.

    For each date in the answer, at any depth: the value must fall within its field's
    ``minDate``/``maxDate`` (inclusive) and off its ``unavailableDates``. For a range END
    field (one declaring ``rangeStart``) the end must be on or after its start in the same group and the
    inclusive day-count between them within ``minDays``/``maxDays``. Two ``date-time`` ends are
    ordered by instant (``by: "time"`` when they share a date in the START's offset); two ``date``
    ends on one date are ordered by their ``timeOf`` times when both are given, and that error is
    placed on the END's time field (``by: "time"``). A value that is not a date
    is left to the schema's own ``format`` check. ``place`` is the path of the field, or of a list's item, in
    the answer; the rest is the first broken constraint there, its :class:`FormShapeKind` and the bound it
    names. ``came`` is the answer before its hidden fields left it: where a group may have one of several shapes,
    a field counts only for those that show it. Raises ``ValueError`` for an answer nested too deeply.
    """
    if not holds(schema, _has_date_rule):
        return []
    try:
        return _DateRules(schema).errors(answer, came, [schema], [])
    except RecursionError as exc:
        raise ValueError("answer nests too deeply to check") from exc


def date_constraint_errors(schema: dict[str, Any], answer: dict[str, Any]) -> Iterator[DateConstraintError]:
    """The :func:`date_refusals` of ``answer`` as ``(field, kind, params)``, the form's own field that holds each."""
    for place, kind, params in date_refusals(schema, answer):
        yield str(place[0]), kind, params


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
    """The required fields: the names ``schema`` and what it joins list, and in draft-03 each property that says so."""
    lists = [part.get("required") for part in FormFields(schema).parts([schema], chosen=False)]
    on_property = [name for name, prop in properties.items() if isinstance(prop, dict) and prop.get("required") is True]
    return [
        str(name) for name in [*(name for listed in lists if isinstance(listed, list) for name in listed), *on_property]
    ]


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


def _names_its_choices(node: dict[str, Any]) -> bool:
    return node.get("type") == "string" and "enum" not in node and named_choices(node) is not None


def _judged_by_values(node: dict[str, Any]) -> dict[str, Any]:
    # A schema whose choices are named, judged by their values as an ``enum`` is: a version of JSON
    # Schema without ``const`` would read every member of the ``oneOf`` as admitting anything.
    named = named_choices(node) if _names_its_choices(node) else None
    if named is None:
        return node
    return {**{key: value for key, value in node.items() if key != "oneOf"}, "enum": [choice.value for choice in named]}


def effective_answer_schema(schema: dict[str, Any], data: Any, choices: Any = ()) -> dict[str, Any]:
    """Return ``schema`` shaped for answer validation: per-send option lists applied, reaction-fed choices typed-only.

    A list of named choices (a ``oneOf`` of consts) is judged by its values, at any depth. A per-send list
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
    if holds(schema, _names_its_choices):
        fields = FormShapes(schema, lambda _: False)
        schema = fields.rewritten(lambda shape: ((node, _judged_by_values(node)) for node in shape.nodes))
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not (options or choice_set):
        return schema
    new_properties = dict(properties)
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
