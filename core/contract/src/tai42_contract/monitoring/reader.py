"""The read/query half of the monitoring contract.

Implement only if the backend has a read API. A read-incapable backend still
exposes a ``reader`` object, but its methods raise ``MonitoringReadNotSupportedError``
on call (never a silent no-op).

OpenTelemetry has no read/query standard — each backend invents its own read
surface — so this face is the abstraction's real value.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from tai42_contract.monitoring.models import (
    MetricsCapability,
    MetricsQuery,
    MetricsResult,
    MonitoringFilter,
    MonitoringObservation,
    MonitoringTrace,
    OrderBy,
    SpanKind,
    SpanWindowItem,
)


@runtime_checkable
class MonitoringReader(Protocol):
    """Query totals/analytics and the runtime span window."""

    def metrics_capability(self) -> MetricsCapability:
        """Declare which neutral measures and dimensions ``query_metrics`` serves.

        A pure capability declaration (no I/O), so a caller can tell a panel the
        backend cannot serve from one it served empty, WITHOUT issuing a query that
        swallows the difference. ``query_metrics`` raises
        ``MonitoringReadNotServedError`` for anything outside this set.
        """
        ...

    async def query_metrics(self, query: MetricsQuery) -> MetricsResult:
        """Totals / analytics screen — server-side aggregation.

        Aggregates the requested :class:`Measure` set grouped by the requested
        :class:`Dimension` set over the query window. A measure or dimension outside
        :meth:`metrics_capability` raises ``MonitoringReadNotServedError`` — never
        a silent zero.
        """
        ...

    async def list_spans_in_window(
        self,
        t0: datetime,
        t1: datetime,
        *,
        run: str | None = None,
        kind: SpanKind | None = None,
        filter_: MonitoringFilter | None = None,
        order_by: OrderBy | None = None,
    ) -> list[SpanWindowItem]:
        """The smallest spans that ran in the half-open window ``[t0, t1)``.

        CONTRACT GUARANTEE: exactly one item per tool execution in the
        window. Every reader performs this tool-granularity selection — it is
        not an optional filter. A reader selects steps by the producers' marker:
        an observation whose metadata ``tai42.step_role`` is one of
        ``NON_STEP_ROLES`` (``grouping``, ``sub_step`` or ``internal``) is never
        an item; generations and events are never items.

        ``run`` scopes to a single run (one trace); ``None`` = all runs in the
        window. ``kind`` narrows WITHIN the tool-granularity set (never widens
        or overrides the guarantee). ``filter`` applies the neutral
        ``MonitoringFilter`` clauses (tags live here, not as a discrete param).
        ``order_by`` sorts the result; omitted ⇒ newest-first (``start`` desc).
        An unserved ``order_by.field`` or filter clause raises
        ``MonitoringReadNotServedError``.
        """
        ...

    async def get_trace(self, trace_id: str, *, with_payloads: bool = True) -> MonitoringTrace:
        """Fetch one COMPLETE trace with every observation.

        Its top-level attributes are the root record's attribution tags and metadata, its input and output, and the
        run's total cost.

        ``with_payloads`` gives every observation its full input and output. Without it the reader asks its backend
        for none, and the trace's and every observation's ``input`` and ``output`` are ``None``; everything else is
        the same.

        Used for replay / evaluation / normalization. Always returns a trace or raises — never ``None``. An absent trace
        raises ``TraceNotFoundError``; a transient/backend failure (e.g. a timeout)
        propagates its error so the caller sees the failure and may retry.
        Distinct from ``list_spans_in_window`` (trimmed dashboard units).
        """
        ...

    async def get_observation(self, trace_id: str, observation_id: str) -> MonitoringObservation:
        """One observation of a trace, with its full input/output.

        An absent observation raises ``ObservationNotFoundError``; an absent trace raises
        ``TraceNotFoundError``; any other backend failure propagates.
        """
        ...
