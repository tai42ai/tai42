"""``InMemoryOtelReader``: a test helper that reads ``OtelWriter`` records back without a backend.

It maps each finished span of an ``InMemorySpanExporter`` back to a ``MonitoringObservation``
through the writer's attribute schema (the reader is the schema's inverse), so a consumer's
proof test walks and resolves a recording with no running backend. Flush the writer before
reading. Every list and aggregate read raises ``MonitoringReadNotSupportedError``; the declarations
serve no sort and no measure.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, override

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from tai42_contract.monitoring import (
    MetricsCapability,
    MetricsQuery,
    MetricsResult,
    MonitoringFilter,
    MonitoringObservation,
    MonitoringReader,
    MonitoringReadNotSupportedError,
    MonitoringTrace,
    ObservationNotFoundError,
    OrderBy,
    SpanKind,
    SpanWindowItem,
    TraceNotFoundError,
)

from tai42_kit.monitoring.decode import (
    decode_payload,
    decode_producer_metadata,
    decode_trace_metadata,
    decode_trace_tags,
)
from tai42_kit.monitoring.otel import attributes as attr
from tai42_kit.monitoring.trace_assembly import assemble_trace

__all__ = ["InMemoryOtelReader", "span_to_observation"]

_NOT_SUPPORTED = "in-memory test reader"


def _ts(ns: int | None) -> datetime | None:
    return None if ns is None else datetime.fromtimestamp(ns / 1e9, tz=UTC)


def _int_attribute(attributes: Mapping[str, Any], key: str) -> int | None:
    value = attributes.get(key)
    return None if value is None else int(value)


def span_to_observation(span: ReadableSpan, *, with_payloads: bool = True) -> MonitoringObservation:
    """One exported span as the observation the writer recorded; its input and output only ``with_payloads``."""
    attributes: Mapping[str, Any] = span.attributes or {}
    kind = SpanKind(attributes[attr.SPAN_KIND])
    context = span.get_span_context()
    status_message = attributes.get(attr.STATUS_MESSAGE)
    if status_message is None and span.status.status_code is StatusCode.ERROR:
        status_message = span.status.description
    input_key, output_key = attr.input_attribute(kind), attr.output_attribute(kind)
    span_id = format(context.span_id, "016x") if context else ""
    return MonitoringObservation(
        id=span_id,
        trace_id=format(context.trace_id, "032x") if context else None,
        parent_id=format(span.parent.span_id, "016x") if span.parent is not None else None,
        kind=kind,
        name=span.name,
        level=attributes.get(attr.LEVEL),
        status_message=status_message,
        input=decode_payload(attributes[input_key]) if with_payloads and input_key in attributes else None,
        output=decode_payload(attributes[output_key]) if with_payloads and output_key in attributes else None,
        metadata=decode_producer_metadata(attributes, span_id),
        input_tokens=_int_attribute(attributes, attr.GEN_AI_USAGE_INPUT_TOKENS),
        output_tokens=_int_attribute(attributes, attr.GEN_AI_USAGE_OUTPUT_TOKENS),
        total_tokens=_int_attribute(attributes, attr.USAGE_TOTAL_TOKENS),
        model=attributes.get(attr.GEN_AI_RESPONSE_MODEL, attributes.get(attr.GEN_AI_REQUEST_MODEL)),
        start=_ts(span.start_time),
        end=_ts(span.end_time),
    )


class InMemoryOtelReader(MonitoringReader):
    """A ``MonitoringReader`` over an ``InMemorySpanExporter``'s finished spans."""

    def __init__(self, exporter: InMemorySpanExporter) -> None:
        """Read the spans ``exporter`` holds."""
        self._exporter = exporter

    def _trace_spans(self, trace_id: str) -> list[ReadableSpan]:
        spans = [
            s
            for s in self._exporter.get_finished_spans()
            if s.context is not None and format(s.context.trace_id, "032x") == trace_id
        ]
        if not spans:
            raise TraceNotFoundError(f"trace {trace_id} not found")
        return sorted(spans, key=lambda s: s.start_time or 0)

    async def get_trace(self, trace_id: str, *, with_payloads: bool = True) -> MonitoringTrace:
        """Every observation of ``trace_id``, with its root's attribution tags and metadata.

        Its root is the earliest observation whose parent is not in the trace; ``TraceNotFoundError`` when absent.
        """
        spans = self._trace_spans(trace_id)
        observations = [span_to_observation(s, with_payloads=with_payloads) for s in spans]
        ids = {o.id for o in observations}
        root_index = next((i for i, o in enumerate(observations) if o.parent_id not in ids), None)
        if root_index is None:
            return assemble_trace(trace_id, observations, None)
        root_attributes = spans[root_index].attributes or {}
        return assemble_trace(
            trace_id,
            observations,
            observations[root_index].id,
            tags=decode_trace_tags(root_attributes),
            metadata=decode_trace_metadata(root_attributes),
        )

    async def get_observation(self, trace_id: str, observation_id: str) -> MonitoringObservation:
        """One observation; ``TraceNotFoundError`` / ``ObservationNotFoundError`` when absent."""
        for span in self._trace_spans(trace_id):
            if span.context is not None and format(span.context.span_id, "016x") == observation_id:
                return span_to_observation(span)
        raise ObservationNotFoundError(f"observation {observation_id} not found in trace {trace_id}")

    def metrics_capability(self) -> MetricsCapability:
        """No measure and no dimension is served."""
        return MetricsCapability(measures=frozenset(), dimensions=frozenset())

    @override
    async def query_metrics(self, query: MetricsQuery) -> MetricsResult:
        """Not supported."""
        raise MonitoringReadNotSupportedError(_NOT_SUPPORTED)

    @override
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
        """Not supported."""
        raise MonitoringReadNotSupportedError(_NOT_SUPPORTED)
