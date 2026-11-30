"""Sort resolution for the span window."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tai42_contract.monitoring import MonitoringReadNotServedError, OrderBy, SpanWindowItem

_SPAN_SORT_FIELDS = frozenset({"start", "end", "duration", "name", "id"})


def _sort_window_items(items: list[SpanWindowItem], order_by: OrderBy | None) -> list[SpanWindowItem]:
    field = "start" if order_by is None else order_by.field
    direction = "desc" if order_by is None else order_by.direction
    if field not in _SPAN_SORT_FIELDS:
        raise MonitoringReadNotServedError(
            f"list_spans_in_window cannot sort on {field!r}; supported: {sorted(_SPAN_SORT_FIELDS)}"
        )

    def _key(item: SpanWindowItem) -> Any:
        if field == "duration":
            if item.end is None:
                return None
            return (item.end - item.start).total_seconds()
        return getattr(item, field)

    return _none_last_sorted(items, _key, direction == "desc")


def _none_last_sorted(items: list[Any], key: Callable[[Any], Any], reverse: bool) -> list[Any]:
    """Sort by ``key`` with ``None``-keyed items always last, so a ``None`` never participates in comparison."""
    present = [it for it in items if key(it) is not None]
    missing = [it for it in items if key(it) is None]
    present.sort(key=key, reverse=reverse)
    return present + missing
