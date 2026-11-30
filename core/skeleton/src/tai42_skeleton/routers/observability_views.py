"""The observability routes' wire views of monitoring results.

Pure functions over contract models, none owning a reader: the metrics summary, series and
by-model rows (read as neutral measures off the typed :class:`MetricsRow`, never hunting a
column or a date), the trace and outline mapping, and the backend's metrics declaration in wire
names.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from tai42_contract.monitoring import (
    Dimension,
    Measure,
    MetricsCapability,
    MetricsResult,
    MetricsRow,
    MonitoringTrace,
)

if TYPE_CHECKING:
    from tai42_contract.monitoring import MonitoringObservation


def capabilities_view(metrics: MetricsCapability) -> dict[str, Any]:
    """The backend's metrics declaration in wire names."""
    return {
        "metrics": {
            "measures": sorted(m.value for m in metrics.measures),
            "dimensions": sorted(d.value for d in metrics.dimensions),
        },
    }


# ---------------------------------------------------------------------------
# Metrics-row readers (Dashboard tab)
# ---------------------------------------------------------------------------


def _measure_float(row: MetricsRow, measure: Measure) -> float:
    """Read a measure's value off a typed row as a float.

    The backend maps every requested measure onto the row, so the key is present; a
    missing key is a backend-contract violation and raises loudly (never a silent
    zero). A ``None`` value is a genuine "no data" for a served measure and reads as
    ``0.0`` for the tile.
    """
    value = row.measures[measure]
    return float(value) if value is not None else 0.0


def _measure_int(row: MetricsRow, measure: Measure) -> int:
    """Read a measure's value off a typed row as an int (see :func:`_measure_float`)."""
    return int(_measure_float(row, measure))


def summary_from_rows(rows: list[MetricsRow]) -> dict[str, Any]:
    """The Dashboard summary tile derived from the first (ungrouped) metrics row.

    Empty rows → all zeros. ``avgCostPerRun`` / ``avgTokensPerRun`` are derived
    from the totals; ``timeToFirstTokenMs`` is always ``None`` (the dashboard
    requests no measure that feeds it — the field is kept for a stable response
    shape).
    """
    if not rows:
        return {
            "totalRuns": 0,
            "totalCost": 0.0,
            "totalTokens": 0,
            "averageLatencyMs": 0,
            "avgCostPerRun": 0.0,
            "avgTokensPerRun": 0,
            "timeToFirstTokenMs": None,
        }
    row = rows[0]
    total_runs = _measure_int(row, Measure.COUNT)
    total_cost = _measure_float(row, Measure.COST)
    total_tokens = _measure_int(row, Measure.TOKENS)
    return {
        "totalRuns": total_runs,
        "totalCost": total_cost,
        "totalTokens": total_tokens,
        "averageLatencyMs": _measure_int(row, Measure.LATENCY),
        "avgCostPerRun": (total_cost / total_runs) if total_runs else 0.0,
        "avgTokensPerRun": int(total_tokens / total_runs) if total_runs else 0,
        "timeToFirstTokenMs": None,
    }


def time_series_from_rows(rows: list[MetricsRow]) -> list[dict[str, Any]]:
    """Per-bucket series points for the Dashboard chart, one per granularity row.

    ``bucket`` is the backend's time-bucket label off the typed row (never hunted
    out of the values).
    """
    return [
        {
            "bucket": row.bucket,
            "runs": _measure_int(row, Measure.COUNT),
            "cost": _measure_float(row, Measure.COST),
            "avgLatencyMs": _measure_int(row, Measure.LATENCY),
            "totalTokens": _measure_int(row, Measure.TOKENS),
        }
        for row in rows
    ]


def map_model_rows(res: MetricsResult | None) -> list[dict[str, Any]]:
    """Per-model breakdown rows, top 8 by cost.

    Empty when the by-model panel is unavailable — the backend does not declare the
    model dimension (see ``get_metrics``), so no query was issued.
    """
    if res is None:
        return []
    rows = [
        {
            "model": row.dimensions.get(Dimension.MODEL) or "unknown",
            "calls": _measure_int(row, Measure.COUNT),
            "cost": _measure_float(row, Measure.COST),
            "totalTokens": _measure_int(row, Measure.TOKENS),
            "avgLatencyMs": _measure_int(row, Measure.LATENCY),
        }
        for row in res.rows
    ]
    rows.sort(key=lambda r: r["cost"], reverse=True)
    return rows[:8]


# ---------------------------------------------------------------------------
# Trace / outline mapping
# ---------------------------------------------------------------------------


def _map_span_outline(o: MonitoringObservation) -> dict[str, Any]:
    # ``metadata`` passes through WHOLE and opaque — the platform reads no consumer
    # key out of it.
    return {
        "id": o.id,
        "parentId": o.parent_id,
        "traceId": o.trace_id,
        "name": o.name,
        "kind": o.kind.value if o.kind is not None else None,
        "level": o.level,
        "statusMessage": o.status_message,
        "start": o.start.isoformat() if o.start else None,
        "end": o.end.isoformat() if o.end else None,
        "model": o.model,
        "inputTokens": o.input_tokens,
        "outputTokens": o.output_tokens,
        "totalTokens": o.total_tokens,
        "metadata": o.metadata,
    }


def _map_span(o: MonitoringObservation) -> dict[str, Any]:
    return {**_map_span_outline(o), "input": o.input, "output": o.output}


def map_trace(trace: MonitoringTrace) -> dict[str, Any]:
    """The single-run detail view: trace attributes plus every span."""
    return {
        "traceId": trace.id,
        "timestamp": trace.timestamp.isoformat() if trace.timestamp else None,
        "tags": list(trace.tags or []),
        "totalCost": trace.total_cost,
        "input": trace.input,
        "output": trace.output,
        "metadata": trace.metadata,
        "spans": [_map_span(o) for o in (trace.observations or [])],
    }


def map_trace_outline(trace: MonitoringTrace) -> dict[str, Any]:
    """The span tree of one run: every span without its input and output."""
    return {"traceId": trace.id, "spans": [_map_span_outline(o) for o in (trace.observations or [])]}
