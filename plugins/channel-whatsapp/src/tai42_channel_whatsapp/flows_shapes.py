"""A form field's declared shape on a WhatsApp Flow: what Meta checks on the control, what the data endpoint checks.

Meta's Flow controls check some shapes themselves before a screen's footer acts: ``required`` on every
input control, ``pattern`` on a ``TextInput`` drawn with the text or number keyboard (with a mandatory
``helper-text``), ``min-chars``/``max-chars`` on a ``TextInput``, ``max-length`` on a ``TextArea``,
``min/max-selected-items`` on a ``CheckboxGroup``/``ChipsSelector``, and the calendar bounds, excluded
days and range span of a ``CalendarPicker``. Every other shape — an ``email``/``time``/``date-time``
format, a number bound, a ``pattern`` on the email/phone keyboard or a text area, a range split over
two controls, any other keyword — is checked by the platform's one form-shape check at this channel's
data endpoint, so a form carrying one is published endpoint-driven (:func:`field_needs_endpoint`).

A control that can show an error carries Meta's ``error-message`` bound to the screen-data key
``<name>__err``; a ``rangeStart`` pair drawn as one range control binds its START's ``__err``,
the object ``{start-date, end-date}`` carrying each end's text. The endpoint fills each text with
the caller's ``wording.form.fields[<name>].required`` for a missing value or ``invalid`` for any
other shape, else the conversation's text of this channel's own reply for the broken shape
(:mod:`~tai42_channel_whatsapp.control_texts`). A shape drawn as a native ``pattern`` carries the
helper text Meta requires: the field's description, else the caller's ``invalid`` sentence, else
:func:`helper_word`, which names the expected form with an example where the shape has one. On an
optional control the drawn ``pattern`` also admits the empty value, which is the field left
unanswered.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple

from tai42_contract.interactions import FormShapeKind
from tai42_contract.interactions.models import named_choices
from tai42_kit.interactions import FORMAT_PATTERNS, TIME_OF_KEY, TYPED_TIME_PATTERN

from tai42_channel_whatsapp.control_texts import CONTROL_TEXT_MAX_CHARS, built_in_control_text, control_code

#: The Flow controls Meta lets carry an ``error-message`` (outside a ``Form`` wrapper, as here).
ERROR_MESSAGE_TYPES = frozenset(
    {"TextInput", "TextArea", "Dropdown", "RadioButtonsGroup", "CheckboxGroup", "CalendarPicker"}
)

#: Meta's ``error-message`` cap per control: 30 characters on a text control, 80 elsewhere.
ERROR_MESSAGE_MAX_CHARS = {
    "TextInput": CONTROL_TEXT_MAX_CHARS,
    "TextArea": CONTROL_TEXT_MAX_CHARS,
    "Dropdown": 80,
    "RadioButtonsGroup": 80,
    "CheckboxGroup": 80,
    "CalendarPicker": 80,
}

#: The whole-number shape an ``integer`` draws as a native ``pattern`` (Meta's number keyboard admits a decimal).
INTEGER_PATTERN = "^-?[0-9]+$"

#: The sample sentence an ``__err`` screen-data declaration carries (Meta requires an example per key).
ERROR_EXAMPLE = built_in_control_text("control_other")

#: The key a date carries that is the date of a date-and-time field: ``{"name", "timeZone"}``.
DATE_TIME_KEY = "dateTime"

# The keywords that only describe or draw a field — never a shape a value can break.
_DRAWING_KEYWORDS = frozenset(
    {
        "type",
        "title",
        "description",
        "default",
        "examples",
        "inputMode",
        "control",
        "visibleWhen",
        "$comment",
        "readOnly",
        "writeOnly",
        "deprecated",
        DATE_TIME_KEY,
    }
)

# The helper text a natively checked ``format`` shows when the field has no description and the
# caller no ``invalid`` sentence: the expected form with an example that passes its pattern (within 80).
_FORMAT_HELPERS = {
    "time": "A time as HH:MM, like 09:30",
    "date-time": "Date, time and zone, like 2030-12-31T09:30:00+01:00",
}

# The helper text of the whole-number pattern an ``integer`` draws (within 80).
_TYPE_HELPERS = {"integer": "A whole number, like 42"}

# The text-keyboard input types Meta applies a TextInput ``pattern`` to (absent is the text keyboard).
_PATTERN_INPUT_TYPES = (None, "number")


class NativePattern(NamedTuple):
    """A ``pattern`` Meta checks on a control: the regex, the shape it stands for, and that shape's bound."""

    pattern: str
    kind: FormShapeKind
    params: Mapping[str, Any]


def helper_word(kind: FormShapeKind, params: Mapping[str, Any]) -> str:
    """The helper text a native ``pattern`` of ``kind`` shows when nothing else words it — within Meta's 80.

    A ``time``/``date-time`` format and the whole-number shape show the expected form with an
    example; any other shape shows the built-in text of its control's error.
    """
    if kind is FormShapeKind.FORMAT and str(params.get("format")) in _FORMAT_HELPERS:
        return _FORMAT_HELPERS[str(params.get("format"))]
    if kind is FormShapeKind.TYPE and str(params.get("type")) in _TYPE_HELPERS:
        return _TYPE_HELPERS[str(params.get("type"))]
    return built_in_control_text(control_code(kind, params))


def native_pattern(prop: dict[str, Any], component: dict[str, Any]) -> NativePattern | None:
    """The :class:`NativePattern` Meta checks on this control, or ``None`` when it checks none.

    Meta applies ``pattern`` to a ``TextInput`` drawn with the text or number keyboard only. The
    schema's own ``pattern`` is drawn first; else an ``integer`` draws the whole-number shape and a
    ``time``/``date-time`` string the platform's format regex — the very regex the answer door
    matches, so the control lets through exactly the shapes the door accepts (the calendar validity
    of a matched value is the endpoint's). Its ``kind`` and ``params`` word the helper text.

    Meta checks the pattern on an empty value too, so an optional control draws it admitting the
    empty value (:func:`_admitting_empty`): a field left empty is not answered, never refused.
    """
    if component.get("type") != "TextInput" or component.get("input-type") not in _PATTERN_INPUT_TYPES:
        return None
    drawn = _shape_pattern(prop)
    if drawn is None or component.get("required") is True:
        return drawn
    return drawn._replace(pattern=_admitting_empty(drawn.pattern))


def _shape_pattern(prop: dict[str, Any]) -> NativePattern | None:
    # The pattern that stands for the field's shape: the schema's own, else the whole-number
    # shape of an ``integer``, else the platform's regex of a ``time``/``date-time`` format.
    pattern = prop.get("pattern")
    if isinstance(pattern, str):
        return NativePattern(pattern, FormShapeKind.PATTERN, {"pattern": pattern})
    if prop.get("type") == "integer":
        return NativePattern(INTEGER_PATTERN, FormShapeKind.TYPE, {"type": "integer"})
    form_format = prop.get("format")
    if form_format in ("time", "date-time"):
        drawn = TYPED_TIME_PATTERN if form_format == "time" else FORMAT_PATTERNS[form_format]
        return NativePattern(drawn, FormShapeKind.FORMAT, {"format": form_format})
    return None


def _admitting_empty(pattern: str) -> str:
    # ``pattern`` also admitting the empty value; any non-empty value it admits exactly as before,
    # whether Meta matches the whole value or searches it.
    return f"^$|(?:{pattern})"


def _choice_list_is_native(keyword: str, prop: dict[str, Any]) -> bool:
    # Whether ``keyword`` says no more than which choices the drawn list offers.
    if keyword == "enum":
        return True
    if keyword == "oneOf":
        return named_choices(prop) is not None
    items = prop.get("items")
    if not isinstance(items, dict):
        return True
    return not set(items) - {"type", "enum"} - ({"oneOf"} if named_choices(items) is not None else set())


def _keyword_is_native(
    keyword: str, prop: dict[str, Any], component: dict[str, Any], merged: bool, properties: Mapping[str, Any]
) -> bool:
    # Whether Meta's control checks ``keyword`` of ``prop`` itself. A ``timeOf`` naming a range START
    # only places the time; on the END's time it orders that time after the START's, which no Meta
    # control compares.
    ctype = component.get("type")
    if keyword == TIME_OF_KEY:
        date_prop = properties.get(prop[TIME_OF_KEY]) if isinstance(prop[TIME_OF_KEY], str) else None
        return not (isinstance(date_prop, Mapping) and "rangeStart" in date_prop)
    if keyword in ("enum", "oneOf", "items"):
        return _choice_list_is_native(keyword, prop)
    if keyword == "format":
        return prop.get("format") == "date"
    if keyword == "pattern":
        return native_pattern(prop, component) is not None and isinstance(prop.get("pattern"), str)
    if keyword == "minLength":
        return ctype == "TextInput"
    if keyword == "maxLength":
        return ctype in ("TextInput", "TextArea")
    if keyword in ("minItems", "maxItems"):
        return ctype in ("CheckboxGroup", "ChipsSelector")
    if keyword in ("minDate", "maxDate", "unavailableDates"):
        return ctype == "CalendarPicker" or merged
    if keyword in ("rangeStart", "minDays", "maxDays"):
        return merged
    return False


def field_needs_endpoint(
    prop: dict[str, Any], component: dict[str, Any], merged: bool, properties: Mapping[str, Any]
) -> bool:
    """Whether a field carries a shape its drawn Meta control does not check natively.

    ``component`` is the field's bare Flow control, ``merged`` whether the field is one end of a
    ``rangeStart`` pair drawn as ONE range control (whose span and order Meta checks) and
    ``properties`` the form's properties (a ``timeOf`` time reads its date there). Every keyword
    that only describes or draws the field is ignored; any other keyword is native only when the
    control checks it (see the module docstring).
    """
    return any(
        not _keyword_is_native(keyword, prop, component, merged, properties)
        for keyword in prop
        if keyword not in _DRAWING_KEYWORDS
    )


def error_binding(cname: str) -> str:
    """The ``${data.<cname>__err}`` reference a control's ``error-message`` reads (a range control's, an object)."""
    return f"${{data.{cname}__err}}"
