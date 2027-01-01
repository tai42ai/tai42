"""The replies the channel declares for a form's controls, and which one each broken shape shows."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.interactions import FormShapeKind

from tai42_channel_whatsapp.channel import WhatsAppChannel
from tai42_channel_whatsapp.control_texts import CONTROL_TEXT_MAX_CHARS, built_in_control_text, control_code
from tai42_channel_whatsapp.flows_shapes import ERROR_MESSAGE_MAX_CHARS

# Every kind's bounds, as the form-shape check gives them, with the text its control shows.
_SHOWN: list[tuple[FormShapeKind, dict[str, Any], str]] = [
    (FormShapeKind.REQUIRED, {}, "This field is required"),
    (FormShapeKind.TYPE, {"type": "integer"}, "Enter a whole number"),
    (FormShapeKind.TYPE, {"type": "number"}, "Enter a number"),
    (FormShapeKind.TYPE, {"type": "boolean"}, "Enter a valid value"),
    (FormShapeKind.FORMAT, {"format": "email"}, "Use name@example.com"),
    (FormShapeKind.FORMAT, {"format": "date"}, "Use YYYY-MM-DD"),
    (FormShapeKind.FORMAT, {"format": "time"}, "Use HH:MM"),
    (FormShapeKind.FORMAT, {"format": "date-time"}, "Use YYYY-MM-DDTHH:MM:SS+HH:MM"),
    (FormShapeKind.FORMAT, {"format": "uuid"}, "Not in the expected form"),
    (FormShapeKind.PATTERN, {"pattern": "^x$"}, "Not in the expected form"),
    (FormShapeKind.MIN_LENGTH, {"minLength": 2}, "Too short"),
    (FormShapeKind.MAX_LENGTH, {"maxLength": 2}, "Too long"),
    (FormShapeKind.MINIMUM, {"minimum": 2}, "Too low"),
    (FormShapeKind.MAXIMUM, {"maximum": 2}, "Too high"),
    (FormShapeKind.MIN_ITEMS, {"minItems": 2}, "Choose more options"),
    (FormShapeKind.MAX_ITEMS, {"maxItems": 2}, "Choose fewer options"),
    (FormShapeKind.ENUM, {}, "Choose an offered option"),
    (FormShapeKind.MIN_DATE, {"minDate": "2026-05-01"}, "Choose a later date"),
    (FormShapeKind.MAX_DATE, {"maxDate": "2026-05-01"}, "Choose an earlier date"),
    (FormShapeKind.DATE_UNAVAILABLE, {}, "That date is unavailable"),
    (FormShapeKind.RANGE_ORDER, {"rangeStart": "start", "by": "date"}, "End is before start"),
    (FormShapeKind.RANGE_ORDER, {"rangeStart": "start", "by": "time"}, "End time is before start"),
    (FormShapeKind.RANGE_SPAN, {"minDays": 2}, "Range length not allowed"),
    (FormShapeKind.OTHER, {"keyword": "multipleOf"}, "Not an accepted value"),
]


@pytest.mark.parametrize(("kind", "params", "text"), _SHOWN)
def test_a_broken_shape_shows_its_controls_built_in_text(kind: FormShapeKind, params: dict[str, Any], text: str):
    assert built_in_control_text(control_code(kind, params)) == text


def test_every_kind_has_a_text_and_every_declared_code_is_shown():
    assert {kind for kind, _, _ in _SHOWN} == set(FormShapeKind)
    declared = {declaration.code for declaration in WhatsAppChannel.reply_texts}
    assert {control_code(kind, params) for kind, params, _ in _SHOWN} == declared


def test_every_declared_text_fits_every_control():
    assert min(ERROR_MESSAGE_MAX_CHARS.values()) == CONTROL_TEXT_MAX_CHARS
    for declaration in WhatsAppChannel.reply_texts:
        assert len(str(declaration.default)) <= CONTROL_TEXT_MAX_CHARS, declaration.code
        assert declaration.tokens == ()
