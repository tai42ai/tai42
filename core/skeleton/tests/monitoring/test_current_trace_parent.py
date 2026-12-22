"""``current_trace_parent`` reads the live span as one parent context, or ``None`` when no span is live."""

from __future__ import annotations

import pytest
from tai42_contract.monitoring import MONITORING_PARENT_SPAN_ID_KEY, MONITORING_TRACE_ID_KEY, SpanKind, TraceContext
from tai42_kit.monitoring import begin_run_trace
from tai42_kit.monitoring.otel import OtelWriter

from tai42_skeleton.monitoring import (
    current_trace_parent,
)

from .._fakes.otel_monitoring import OtelSpanCapture

pytestmark = pytest.mark.usefixtures("monitoring_registry_cleared")


@pytest.fixture
def writer(otel_monitoring: OtelSpanCapture) -> OtelWriter:
    return otel_monitoring.writer


def test_under_a_live_span_it_is_that_spans_trace_and_id(writer: OtelWriter) -> None:
    with writer.start_span(name="caller", kind=SpanKind.CHAIN) as span:
        parent = current_trace_parent()
        trace_id = writer.current_trace_id()

    assert trace_id
    assert parent == TraceContext(trace_id=trace_id, parent_span_id=span.id)


def test_with_no_live_span_it_is_none(writer: OtelWriter) -> None:
    assert current_trace_parent() is None


def test_under_the_no_op_writer_it_is_none() -> None:
    assert current_trace_parent() is None


@pytest.mark.usefixtures("process_app_bound")
def test_inside_a_run_under_a_lineage_its_config_names_it_is_that_lineage(writer: OtelWriter) -> None:
    lineage = TraceContext(trace_id="1" * 32, parent_span_id="c" * 16)
    config = {
        "configurable": {
            MONITORING_TRACE_ID_KEY: lineage.trace_id,
            MONITORING_PARENT_SPAN_ID_KEY: lineage.parent_span_id,
        }
    }
    root = begin_run_trace(config)
    with root.step():
        parent = current_trace_parent()
    root.end()

    assert parent == lineage
