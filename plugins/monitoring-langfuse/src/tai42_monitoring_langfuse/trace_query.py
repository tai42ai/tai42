"""The run read surface: ``get_trace`` and ``get_observation``.

A run is a trace: the observations sharing a trace id. Its root (the one observation marked
``isRootObservation``) carries the run's start, attribution tags and metadata, input and output; its cost is
the sum of every observation's.
"""

from __future__ import annotations

import asyncio

import httpx
from tai42_contract.monitoring import (
    MonitoringObservation,
    MonitoringTrace,
    ObservationNotFoundError,
    TraceNotFoundError,
)
from tai42_kit.monitoring.decode import decode_payload
from tai42_kit.monitoring.trace_assembly import assemble_trace

from tai42_monitoring_langfuse.filters import Clause, string_clause
from tai42_monitoring_langfuse.measures import _nonneg_number
from tai42_monitoring_langfuse.observation_query import (
    ObservationQuery,
    ObservationRow,
    observation_kind,
    producer_metadata,
    record_fields,
    token_counts,
    trace_metadata,
)
from tai42_monitoring_langfuse.query_base import WALK_LIMIT


class TraceQuery(ObservationQuery):
    """Serves the run read surface from the Langfuse observations list."""

    async def get_trace(self, trace_id: str, *, with_payloads: bool = True) -> MonitoringTrace:
        """Every observation of ``trace_id``, with the root's attribution ``tags`` and ``metadata``.

        Zero rows raise ``TraceNotFoundError``; any other failure propagates.
        """
        client = await self._active_client()
        rows = await self._walk_all(
            client,
            fields=record_fields(with_payloads=with_payloads),
            clauses=[string_clause("traceId", trace_id)],
            expand_metadata=True,
        )
        if not rows:
            raise TraceNotFoundError(f"trace {trace_id} not found")
        return await asyncio.to_thread(self._assemble, trace_id, rows)

    def _assemble(self, trace_id: str, rows: list[ObservationRow]) -> MonitoringTrace:
        root = next((row for row in rows if row.is_root_observation), None)
        costs = [row.total_cost for row in rows if _nonneg_number(row.total_cost)]
        # ``rows`` is consumed: a row is released as it is mapped, so the rows' text and the decoded payloads are
        # never all held at once.
        observations = [self._map_observation(rows.pop()) for _ in range(len(rows))]
        return assemble_trace(
            trace_id,
            observations,
            root.id if root is not None else None,
            tags=(root.tags or []) if root is not None else [],
            metadata=trace_metadata(root.metadata) if root is not None else None,
            total_cost=sum(costs) if costs else None,
        )

    async def get_observation(self, trace_id: str, observation_id: str) -> MonitoringObservation:
        """One observation of ``trace_id``.

        An absent trace raises ``TraceNotFoundError``, an absent observation ``ObservationNotFoundError``; any
        other failure propagates.
        """
        client = await self._active_client()
        row = await self._first_row(
            client,
            fields=record_fields(with_payloads=True),
            clauses=[string_clause("traceId", trace_id), string_clause("id", observation_id)],
            expand_metadata=True,
        )
        if row is not None:
            return self._map_observation(row)
        of_trace = await self._first_row(client, fields="core", clauses=[string_clause("traceId", trace_id)], limit=1)
        if of_trace is None:
            raise TraceNotFoundError(f"trace {trace_id} not found")
        raise ObservationNotFoundError(f"observation {observation_id} not found in trace {trace_id}")

    async def _first_row(
        self,
        client: httpx.Client,
        *,
        fields: str,
        clauses: list[Clause],
        expand_metadata: bool = False,
        limit: int = WALK_LIMIT,
    ) -> ObservationRow | None:
        """The first row the clauses match; a page may be empty before the last one, which alone means none."""
        cursor: str | None = None
        while True:
            rows, cursor = await self._list_page(
                client, fields=fields, clauses=clauses, cursor=cursor, expand_metadata=expand_metadata, limit=limit
            )
            if rows:
                return rows[0]
            if not cursor:
                return None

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
            input=decode_payload(row.input),
            output=decode_payload(row.output),
            metadata=producer_metadata(row.metadata, row.id),
            model=row.model,
            **token_counts(row.usage_details),
            start=row.start_time,
            end=row.end_time,
        )
