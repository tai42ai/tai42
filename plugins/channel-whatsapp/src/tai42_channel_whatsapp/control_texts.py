"""The replies only this channel has a place for: the short words a form's control shows under itself.

Meta takes 30 characters in the ``error-message`` of a text control, so a control has words of its own beside the
platform's sentence for the same broken shape, which the form's error line shows.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from tai42_contract.conversations import ReplyTextDeclaration
from tai42_contract.interactions import FormShapeKind

#: The longest text of a control's error every control takes: Meta's cap on a text control.
CONTROL_TEXT_MAX_CHARS: Final = 30


def _control(code: str, when: str, default: str) -> ReplyTextDeclaration:
    return ReplyTextDeclaration(
        code=code,
        description=f"Under a form's field, at most {CONTROL_TEXT_MAX_CHARS} characters: {when}.",
        default=default,
    )


#: What a control shows for each broken shape, by :func:`control_code`.
CONTROL_REPLY_TEXTS: Final = (
    _control("control_required", "the field must be filled and is empty", "This field is required"),
    _control("control_type_integer", "the field takes a whole number", "Enter a whole number"),
    _control("control_type_number", "the field takes a number", "Enter a number"),
    _control("control_type_other", "the field takes another kind of value", "Enter a valid value"),
    _control("control_format_email", "the field takes an email address", "Use name@example.com"),
    _control("control_format_date", "the field takes a date", "Use YYYY-MM-DD"),
    _control("control_format_time", "the field takes a time", "Use HH:MM"),
    _control(
        "control_format_date_time",
        "the field takes a date and time with its time zone",
        "Use YYYY-MM-DDTHH:MM:SS+HH:MM",
    ),
    _control("control_pattern", "the value is not written in the form the field asks", "Not in the expected form"),
    _control("control_min_length", "the text is shorter than the field takes", "Too short"),
    _control("control_max_length", "the text is longer than the field takes", "Too long"),
    _control("control_minimum", "the number is lower than the field takes", "Too low"),
    _control("control_maximum", "the number is higher than the field takes", "Too high"),
    _control("control_min_items", "fewer options are chosen than the field takes", "Choose more options"),
    _control("control_max_items", "more options are chosen than the field takes", "Choose fewer options"),
    _control("control_enum", "the value is none of the options offered", "Choose an offered option"),
    _control("control_min_date", "the date is before the first the field takes", "Choose a later date"),
    _control("control_max_date", "the date is after the last the field takes", "Choose an earlier date"),
    _control("control_date_unavailable", "the date is one the field does not offer", "That date is unavailable"),
    _control("control_range_order", "the range ends on a date before its start", "End is before start"),
    _control(
        "control_range_order_time",
        "the range ends on its start date at a time before its start",
        "End time is before start",
    ),
    _control("control_range_span", "the range is shorter or longer than the field takes", "Range length not allowed"),
    _control("control_other", "the value breaks a rule no other reply names", "Not an accepted value"),
)

_DEFAULTS: Final = {declaration.code: str(declaration.default) for declaration in CONTROL_REPLY_TEXTS}

_TYPE_CODES: Final = {"integer": "control_type_integer", "number": "control_type_number"}

_FORMAT_CODES: Final = {
    "email": "control_format_email",
    "date": "control_format_date",
    "time": "control_format_time",
    "date-time": "control_format_date_time",
}


def control_code(kind: FormShapeKind, params: Mapping[str, Any]) -> str:
    """The reply a control shows for a broken shape of ``kind``, whose bound the form-shape check gave as ``params``."""
    match kind:
        case FormShapeKind.TYPE:
            return _TYPE_CODES.get(str(params["type"]), "control_type_other")
        case FormShapeKind.FORMAT:
            return _FORMAT_CODES.get(str(params["format"]), "control_pattern")
        case FormShapeKind.RANGE_ORDER:
            return "control_range_order_time" if params["by"] == "time" else "control_range_order"
        case _:
            return f"control_{kind.value}"


def built_in_control_text(code: str) -> str:
    """The built-in text of one of this channel's own replies."""
    return _DEFAULTS[code]
