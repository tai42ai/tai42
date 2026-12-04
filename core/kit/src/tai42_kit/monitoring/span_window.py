"""The ``list_spans_in_window`` sort, as the contract's ``OrderBy`` defines it."""

from __future__ import annotations

from typing import Any

from tai42_contract.monitoring import SPAN_WINDOW_SORT_FIELDS, MonitoringReadNotServedError, OrderBy, SpanWindowItem

from tai42_kit.utils.missing_last_sort import sort_missing_last

__all__ = ["sort_span_window"]


def _sort_key(item: SpanWindowItem, field: str) -> Any:
    if field == "duration":
        return None if item.end is None else (item.end - item.start).total_seconds()
    return getattr(item, field)


def sort_span_window(items: list[SpanWindowItem], order_by: OrderBy | None) -> list[SpanWindowItem]:
    """``items`` in ``order_by``'s order, newest start first when it is ``None``; an item missing the key sorts last.

    ``duration`` is ``end - start``. A field outside ``SPAN_WINDOW_SORT_FIELDS`` raises
    ``MonitoringReadNotServedError``.
    """
    field = "start" if order_by is None else order_by.field
    descending = order_by is None or order_by.direction == "desc"
    if field not in SPAN_WINDOW_SORT_FIELDS:
        raise MonitoringReadNotServedError(
            f"list_spans_in_window cannot sort on {field!r}; supported: {sorted(SPAN_WINDOW_SORT_FIELDS)}"
        )
    return sort_missing_last(items, lambda item: _sort_key(item, field), descending)
