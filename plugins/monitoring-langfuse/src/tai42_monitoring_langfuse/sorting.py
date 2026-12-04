"""Sort resolution for the run list."""

from __future__ import annotations

from tai42_contract.monitoring import MonitoringReadNotServedError, OrderBy

TRACE_SORT_FIELDS: frozenset[str] = frozenset({"timestamp", "total_cost", "name", "id", "latency", "total_tokens"})
# The sorts a ranked top-N metrics query serves, with the measure it sums.
RANKED_MEASURE: dict[str, str] = {"total_cost": "totalCost", "total_tokens": "totalTokens"}


def resolve_trace_sort(order_by: OrderBy | None) -> OrderBy:
    """The run-list sort, newest first when none is given; a field outside the declaration is not served."""
    if order_by is None:
        return OrderBy(field="timestamp", direction="desc")
    if order_by.field not in TRACE_SORT_FIELDS:
        raise MonitoringReadNotServedError(
            f"list_traces cannot sort on {order_by.field!r}; supported: {sorted(TRACE_SORT_FIELDS)}"
        )
    return order_by
