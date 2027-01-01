"""The vocabulary of a form field whose value breaks its declared shape.

``SHAPE_KEYWORDS`` are the form-schema keywords that declare a shape a value can break;
``FormShapeKind`` names which shape a value breaks; ``FormShapeError`` is one field's broken
shape with the bound it names and the platform's plain sentence for it; ``shape_reply`` names the
reply a person reads for a broken shape.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any, NamedTuple, assert_never

from pydantic import BaseModel, ConfigDict

#: The form-schema keywords that declare a SHAPE a field's value can break — the JSON-Schema string,
#: number and array bounds, ``pattern`` and ``format``, the platform date constraints, and the
#: ``timeOf`` of a range end's time (the END's time can break the range order).
SHAPE_KEYWORDS: tuple[str, ...] = (
    "pattern",
    "format",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minItems",
    "maxItems",
    "minDate",
    "maxDate",
    "unavailableDates",
    "rangeStart",
    "minDays",
    "maxDays",
    "timeOf",
)


class FormShapeKind(StrEnum):
    """Which declared shape a form field's value breaks — the kind a surface words its error by.

    ``required`` a demanded field is missing; ``type`` the value is not the declared type; the
    keyword kinds name the JSON-Schema keyword broken; ``min_date``/``max_date``/
    ``date_unavailable``/``range_order``/``range_span`` name the platform date constraint broken
    (``range_order`` is keyed to the END date, or to the END's ``timeOf`` time when the two dates
    are equal and the times decide; its ``params["by"]`` reads ``"date"`` or ``"time"``);
    ``other`` is any other keyword (its name rides the error's ``params["keyword"]``).
    """

    REQUIRED = "required"
    TYPE = "type"
    PATTERN = "pattern"
    FORMAT = "format"
    MIN_LENGTH = "min_length"
    MAX_LENGTH = "max_length"
    MINIMUM = "minimum"
    MAXIMUM = "maximum"
    MIN_ITEMS = "min_items"
    MAX_ITEMS = "max_items"
    ENUM = "enum"
    MIN_DATE = "min_date"
    MAX_DATE = "max_date"
    DATE_UNAVAILABLE = "date_unavailable"
    RANGE_ORDER = "range_order"
    RANGE_SPAN = "range_span"
    OTHER = "other"


class FormShapeError(BaseModel):
    """One form field whose value breaks its declared shape. Frozen.

    ``field`` is the top-level property name; ``kind`` the shape broken; ``params`` the bound the
    shape names (``{"minimum": 1}``, ``{"format": "email"}``, ``{"keyword": "multipleOf"}`` for
    ``other``); ``message`` the platform's plain sentence for it. A surface shows the caller's
    ``wording.form.fields[field].required`` for a ``required`` error and
    ``wording.form.fields[field].invalid`` for any other kind, when set, else its own word for
    ``kind`` or ``message``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    field: str
    kind: FormShapeKind
    params: dict[str, Any]
    message: str


class ShapeReply(NamedTuple):
    """The reply a person reads for a broken shape: its code and the bounds that fill its text."""

    code: str
    tokens: dict[str, Any]


_TYPE_CODES = {
    "integer": "field_type_integer",
    "number": "field_type_number",
    "boolean": "field_type_boolean",
    "array": "field_type_array",
    "string": "field_type_string",
}

_FORMAT_CODES = {
    "email": "field_format_email",
    "date": "field_format_date",
    "time": "field_format_time",
    "date-time": "field_format_date_time",
    # A control that takes a day and a clock time, with no place for a zone.
    "datetime-local": "field_format_datetime_local",
}

# Each kind whose text is one, whatever its bound.
_PLAIN_CODES = {
    FormShapeKind.REQUIRED: "field_required",
    FormShapeKind.PATTERN: "field_pattern",
    FormShapeKind.ENUM: "field_enum",
    FormShapeKind.DATE_UNAVAILABLE: "field_date_unavailable",
}

# Each kind whose text names one bound: its code, the text's token and the ``params`` key of the bound.
_BOUND_CODES = {
    FormShapeKind.MIN_LENGTH: ("field_min_length", "min", "minLength"),
    FormShapeKind.MAX_LENGTH: ("field_max_length", "max", "maxLength"),
    FormShapeKind.MINIMUM: ("field_minimum", "min", "minimum"),
    FormShapeKind.MAXIMUM: ("field_maximum", "max", "maximum"),
    FormShapeKind.MIN_ITEMS: ("field_min_items", "min", "minItems"),
    FormShapeKind.MAX_ITEMS: ("field_max_items", "max", "maxItems"),
    FormShapeKind.MIN_DATE: ("field_min_date", "min", "minDate"),
    FormShapeKind.MAX_DATE: ("field_max_date", "max", "maxDate"),
}


def _span_reply(params: Mapping[str, Any]) -> ShapeReply:
    match params:
        case {"minDays": low, "maxDays": high}:
            return ShapeReply("field_range_span", {"min": low, "max": high})
        case {"minDays": low}:
            return ShapeReply("field_range_span_min", {"min": low})
        case _:
            return ShapeReply("field_range_span_max", {"max": params["maxDays"]})


def shape_reply(kind: FormShapeKind, params: Mapping[str, Any]) -> ShapeReply:
    """The reply for a broken shape of ``kind``, its text filled from the bounds in ``params``.

    ``params`` is a :class:`FormShapeError`'s; a kind given without the bound its text names raises
    :class:`KeyError`. Exhaustive over :class:`FormShapeKind`.
    """
    match kind:
        case FormShapeKind.TYPE:
            return ShapeReply(_TYPE_CODES.get(str(params["type"]), "field_type_other"), {})
        case FormShapeKind.FORMAT:
            return ShapeReply(_FORMAT_CODES.get(str(params["format"]), "field_pattern"), {})
        case FormShapeKind.RANGE_ORDER:
            return ShapeReply("field_range_order_time" if params["by"] == "time" else "field_range_order", {})
        case FormShapeKind.RANGE_SPAN:
            return _span_reply(params)
        case FormShapeKind.OTHER:
            # A field missing inside the one the error is keyed to.
            missing = params.get("keyword") == "required"
            return ShapeReply("field_required" if missing else "field_other", {})
        case FormShapeKind.REQUIRED | FormShapeKind.PATTERN | FormShapeKind.ENUM | FormShapeKind.DATE_UNAVAILABLE:
            return ShapeReply(_PLAIN_CODES[kind], {})
        case (
            FormShapeKind.MIN_LENGTH
            | FormShapeKind.MAX_LENGTH
            | FormShapeKind.MINIMUM
            | FormShapeKind.MAXIMUM
            | FormShapeKind.MIN_ITEMS
            | FormShapeKind.MAX_ITEMS
            | FormShapeKind.MIN_DATE
            | FormShapeKind.MAX_DATE
        ):
            code, token, bound = _BOUND_CODES[kind]
            return ShapeReply(code, {token: params[bound]})
        case _ as unreachable:
            assert_never(unreachable)
