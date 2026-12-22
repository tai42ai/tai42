"""A run's trace assembled from its observations."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from tai42_contract.monitoring import MonitoringObservation, SpanKind

from tai42_kit.monitoring.trace_assembly import assemble_trace

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _observation(id_: str, seconds: int, parent_id: str | None = None) -> MonitoringObservation:
    return MonitoringObservation(
        id=id_,
        trace_id="t",
        parent_id=parent_id,
        kind=SpanKind.CHAIN,
        input={"in": id_},
        output={"out": id_},
        metadata={"of": id_},
        start=T0 + timedelta(seconds=seconds),
    )


def test_the_trace_carries_its_roots_fields_and_its_observations_in_start_then_id_order():
    observations = [_observation("c", 2, "r"), _observation("b", 1, "r"), _observation("r", 1)]
    trace = assemble_trace("t", observations, "r", tags=["x"], metadata={"channel": "sms"}, total_cost=0.5)
    assert [o.id for o in trace.observations] == ["b", "r", "c"]
    assert trace.timestamp == T0 + timedelta(seconds=1)
    assert (trace.input, trace.output) == ({"in": "r"}, {"out": "r"})
    assert (trace.id, trace.tags, trace.metadata, trace.total_cost) == ("t", ["x"], {"channel": "sms"}, 0.5)


def test_a_trace_without_its_root_starts_at_its_earliest_observation_and_carries_no_root_fields():
    trace = assemble_trace("t", [_observation("late", 3, "gone"), _observation("early", 0, "gone")], None)
    assert trace.timestamp == T0
    assert (trace.input, trace.output, trace.metadata, trace.tags, trace.total_cost) == (None, None, None, [], None)
