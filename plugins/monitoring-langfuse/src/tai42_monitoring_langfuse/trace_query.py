"""The run read surface: ``get_trace`` and ``get_observation``.

A run is a trace: the observations sharing a trace id. Its root (the one observation marked
``isRootObservation``) carries the run's start, tags, input and output; its cost is the sum of every
observation's.
"""

from __future__ import annotations

from tai42_contract.monitoring import (
    MonitoringObservation,
    MonitoringTrace,
    ObservationNotFoundError,
    TraceNotFoundError,
)

from tai42_monitoring_langfuse.filters import string_clause
from tai42_monitoring_langfuse.measures import _nonneg_number
from tai42_monitoring_langfuse.observation_query import (
    FULL_FIELDS,
    ObservationQuery,
    ObservationRow,
    decode_io,
    observation_kind,
    producer_metadata,
    token_counts,
)


class TraceQuery(ObservationQuery):
    """Serves the run read surface from the Langfuse observations list."""

    async def get_trace(self, trace_id: str) -> MonitoringTrace:
        """Every observation of ``trace_id``; zero rows raise ``TraceNotFoundError``, any other failure propagates."""
        client = await self._active_client()
        rows = await self._walk_all(
            client, fields=FULL_FIELDS, clauses=[string_clause("traceId", trace_id)], expand_metadata=True
        )
        if not rows:
            raise TraceNotFoundError(f"trace {trace_id} not found")
        root = next((row for row in rows if row.is_root_observation), None)
        costs = [row.total_cost for row in rows if _nonneg_number(row.total_cost)]
        observations = sorted((self._map_observation(row) for row in rows), key=lambda o: (o.start, o.id))
        return MonitoringTrace(
            id=trace_id,
            timestamp=root.start_time if root is not None else observations[0].start,
            tags=list(root.tags or []) if root is not None else [],
            input=decode_io(root.input) if root is not None else None,
            output=decode_io(root.output) if root is not None else None,
            metadata=root.metadata if root is not None else None,
            total_cost=sum(costs) if costs else None,
            observations=observations,
        )

    async def get_observation(self, trace_id: str, observation_id: str) -> MonitoringObservation:
        """One observation of ``trace_id``.

        An absent trace raises ``TraceNotFoundError``, an absent observation ``ObservationNotFoundError``; any
        other failure propagates.
        """
        client = await self._active_client()
        rows, _ = await self._list_page(
            client,
            fields=FULL_FIELDS,
            clauses=[string_clause("traceId", trace_id), string_clause("id", observation_id)],
            expand_metadata=True,
        )
        if rows:
            return self._map_observation(rows[0])
        trace_rows, _ = await self._list_page(
            client, fields="core", clauses=[string_clause("traceId", trace_id)], limit=1
        )
        if not trace_rows:
            raise TraceNotFoundError(f"trace {trace_id} not found")
        raise ObservationNotFoundError(f"observation {observation_id} not found in trace {trace_id}")

    @staticmethod
    def _map_observation(row: ObservationRow) -> MonitoringObservation:
        return MonitoringObservation(
            id=row.id,
            trace_id=row.trace_id,
            parent_id=row.parent_observation_id,
            kind=observation_kind(row.type),
            name=row.name,
            level=row.level,
            status_message=row.status_message,
            input=decode_io(row.input),
            output=decode_io(row.output),
            metadata=producer_metadata(row.metadata, row.id),
            model=row.model,
            **token_counts(row.usage_details),
            start=row.start_time,
            end=row.end_time,
        )
