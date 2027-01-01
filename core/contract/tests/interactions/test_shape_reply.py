"""The reply a person reads for each broken form shape."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_contract.interactions import FormShapeKind, shape_reply

_REPLIES: list[tuple[FormShapeKind, dict[str, Any], str, dict[str, Any]]] = [
    (FormShapeKind.REQUIRED, {}, "field_required", {}),
    (FormShapeKind.TYPE, {"type": "integer"}, "field_type_integer", {}),
    (FormShapeKind.TYPE, {"type": ["integer", "null"]}, "field_type_other", {}),
    (FormShapeKind.PATTERN, {"pattern": "^x$"}, "field_pattern", {}),
    (FormShapeKind.FORMAT, {"format": "date-time"}, "field_format_date_time", {}),
    (FormShapeKind.FORMAT, {"format": "datetime-local"}, "field_format_datetime_local", {}),
    (FormShapeKind.FORMAT, {"format": "uuid"}, "field_pattern", {}),
    (FormShapeKind.MIN_LENGTH, {"minLength": 3}, "field_min_length", {"min": 3}),
    (FormShapeKind.MAX_LENGTH, {"maxLength": 3}, "field_max_length", {"max": 3}),
    (FormShapeKind.MINIMUM, {"minimum": 9.5}, "field_minimum", {"min": 9.5}),
    (FormShapeKind.MAXIMUM, {"maximum": 9.5}, "field_maximum", {"max": 9.5}),
    (FormShapeKind.MIN_ITEMS, {"minItems": 1}, "field_min_items", {"min": 1}),
    (FormShapeKind.MAX_ITEMS, {"maxItems": 1}, "field_max_items", {"max": 1}),
    (FormShapeKind.ENUM, {}, "field_enum", {}),
    (FormShapeKind.MIN_DATE, {"minDate": "2027-01-10"}, "field_min_date", {"min": "2027-01-10"}),
    (FormShapeKind.MAX_DATE, {"maxDate": "2027-01-10"}, "field_max_date", {"max": "2027-01-10"}),
    (FormShapeKind.DATE_UNAVAILABLE, {"date": "2027-01-10"}, "field_date_unavailable", {}),
    (FormShapeKind.RANGE_ORDER, {"rangeStart": "s", "by": "date"}, "field_range_order", {}),
    (FormShapeKind.RANGE_ORDER, {"rangeStart": "s", "by": "time"}, "field_range_order_time", {}),
    (FormShapeKind.RANGE_SPAN, {"minDays": 2, "maxDays": 5, "days": 1}, "field_range_span", {"min": 2, "max": 5}),
    (FormShapeKind.RANGE_SPAN, {"minDays": 2, "days": 1}, "field_range_span_min", {"min": 2}),
    (FormShapeKind.RANGE_SPAN, {"maxDays": 5, "days": 6}, "field_range_span_max", {"max": 5}),
    (FormShapeKind.OTHER, {"keyword": "multipleOf"}, "field_other", {}),
    (FormShapeKind.OTHER, {"keyword": "required"}, "field_required", {}),
]


@pytest.mark.parametrize(("kind", "params", "code", "tokens"), _REPLIES)
def test_a_broken_shape_names_its_reply_and_bounds(
    kind: FormShapeKind, params: dict[str, Any], code: str, tokens: dict[str, Any]
):
    assert shape_reply(kind, params) == (code, tokens)


def test_every_kind_has_a_reply():
    assert {kind for kind, *_ in _REPLIES} == set(FormShapeKind)


@pytest.mark.parametrize("kind", [FormShapeKind.MIN_LENGTH, FormShapeKind.MAX_DATE, FormShapeKind.RANGE_SPAN])
def test_a_shape_without_the_bound_its_text_names_raises(kind: FormShapeKind):
    with pytest.raises(KeyError):
        shape_reply(kind, {})
