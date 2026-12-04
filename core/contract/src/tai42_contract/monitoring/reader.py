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
    ListCapability,
    MetricsCapability,
    MetricsQuery,
    MetricsResult,
    MonitoringFilter,
    MonitoringObservation,
    MonitoringTrace,
    MonitoringTraceSummary,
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

    def list_capability(self) -> ListCapability:
        """Declare which sorts ``list_traces`` serves and which filters each sort cannot combine with.

        A pure capability declaration (no I/O), so a caller offers only the sorts and
        filter combinations the backend serves. ``list_traces`` raises
        ``MonitoringReadNotServedError`` for anything outside it.
        """
        ...

    def max_page_size(self) -> int:
        """Declare the largest ``limit`` one ``list_traces`` call accepts.

        A pure declaration (no I/O). A ``limit`` above it raises ``ValueError``.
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

    async def get_trace(self, trace_id: str) -> MonitoringTrace:
        """Fetch one COMPLETE trace with every observation (full input/output).

        Its top-level attributes are the root record's attribution tags and metadata, its input and output, and the
        run's total cost.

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

    async def list_traces(
        self,
        *,
        from_timestamp: datetime | None = None,
        to_timestamp: datetime | None = None,
        limit: int | None = None,
        page: int | None = None,
        filter_: MonitoringFilter | None = None,
        order_by: OrderBy | None = None,
    ) -> list[MonitoringTraceSummary]:
        """List run SUMMARIES matching the filters: one row per trace.

        Built from the backend's list surface plus its batched aggregates — never a per-trace body.
        ``get_trace`` is the only body door. A malformed backend row fails the page loudly (never kept
        as a partial row nor silently skipped).

        ``from_timestamp`` / ``to_timestamp`` bound the trace timestamp to the
        half-open window ``[from, to)``; either may be omitted for an open end.
        ``filter`` applies the neutral ``MonitoringFilter`` clauses (tags live
        here, not as a discrete param). ``order_by`` sorts the result; omitted ⇒
        newest-first (``timestamp`` desc). The sortable fields and the filters
        each sort cannot combine with are declared by ``list_capability``; a sort
        or combination outside it, or another unserved filter clause, raises
        ``MonitoringReadNotServedError``. A read the backend serves only within a
        bound raises ``MonitoringReadTooBroadError`` past it. A ``limit`` above
        ``max_page_size()`` raises ``ValueError``.
        """
        ...

    async def export_traces(
        self,
        *,
        from_timestamp: datetime | None = None,
        to_timestamp: datetime | None = None,
        max_rows: int,
        filter_: MonitoringFilter | None = None,
        order_by: OrderBy | None = None,
    ) -> list[MonitoringTraceSummary]:
        """The run summaries ``list_traces`` would page through, in its order, in one read.

        Returns at most ``max_rows + 1`` rows; more than ``max_rows`` means more runs match. Same window,
        filter, sort and errors as ``list_traces``; a bound the backend cannot read past raises
        ``MonitoringReadTooBroadError``.
        """
        ...
