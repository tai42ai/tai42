"""The span-window sort every reader applies to its items."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.monitoring import MonitoringReadNotServedError, OrderBy, SpanWindowItem

from tai42_kit.monitoring.span_window import sort_span_window

T0 = datetime(2026, 1, 1, 10, tzinfo=UTC)


def _item(item_id: str, start_s: int, end_s: int | None, name: str | None = None) -> SpanWindowItem:
    end = None if end_s is None else T0 + timedelta(seconds=end_s)
    return SpanWindowItem(id=item_id, name=name, start=T0 + timedelta(seconds=start_s), end=end)


ITEMS = [
    _item("a", 0, 10, "beta"),
    _item("b", 5, None, None),
    _item("c", 2, 3, "alpha"),
]


def _ids(items: list[SpanWindowItem]) -> list[str]:
    return [item.id for item in items]


def test_the_default_is_newest_start_first():
    assert _ids(sort_span_window(ITEMS, None)) == ["b", "c", "a"]


@pytest.mark.parametrize(
    ("order_by", "expected"),
    [
        (OrderBy(field="start", direction="asc"), ["a", "c", "b"]),
        (OrderBy(field="end", direction="desc"), ["a", "c", "b"]),
        (OrderBy(field="end", direction="asc"), ["c", "a", "b"]),
        (OrderBy(field="duration", direction="desc"), ["a", "c", "b"]),
        (OrderBy(field="duration", direction="asc"), ["c", "a", "b"]),
        (OrderBy(field="name", direction="asc"), ["c", "a", "b"]),
        (OrderBy(field="id", direction="desc"), ["c", "b", "a"]),
    ],
)
def test_each_field_sorts_with_a_missing_key_last(order_by, expected):
    assert _ids(sort_span_window(ITEMS, order_by)) == expected


def test_an_unsupported_field_is_not_served():
    with pytest.raises(
        MonitoringReadNotServedError,
        match=r"list_spans_in_window cannot sort on 'cost'; supported: \['duration', 'end', 'id', 'name', 'start'\]",
    ):
        sort_span_window(ITEMS, OrderBy(field="cost"))
