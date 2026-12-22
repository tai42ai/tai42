"""A run's trace assembled from its observations: its start, input and output are its root's."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from tai42_contract.monitoring import MonitoringObservation, MonitoringTrace

__all__ = ["assemble_trace"]


def assemble_trace(
    trace_id: str,
    observations: Sequence[MonitoringObservation],
    root_id: str | None,
    *,
    tags: Iterable[str] = (),
    metadata: dict[str, Any] | None = None,
    total_cost: float | None = None,
) -> MonitoringTrace:
    """The trace of ``observations`` (at least one), ordered by start then id.

    The observation ``root_id`` names gives the trace its start, input and output; with no root among them, the
    trace starts at its earliest observation and carries no input or output. ``tags`` and ``metadata`` are the
    run's attribution as its root record carries it.
    """
    ordered = sorted(observations, key=lambda o: (o.start, o.id))
    root = next((o for o in ordered if o.id == root_id), None) if root_id is not None else None
    return MonitoringTrace(
        id=trace_id,
        timestamp=root.start if root is not None else ordered[0].start,
        tags=list(tags),
        input=root.input if root is not None else None,
        output=root.output if root is not None else None,
        metadata=metadata,
        total_cost=total_cost,
        observations=ordered,
    )
