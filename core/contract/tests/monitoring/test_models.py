"""Tests for the monitoring models: the vendor-neutral trace metadata, the reader's
non-optional return contracts, the declared list capability and the neutral observation shape."""

from __future__ import annotations

import inspect

import pytest

from tai42_contract.monitoring.models import MonitoringFilter


def test_set_trace_metadata_has_no_client_name():
    from tai42_contract.monitoring import Span

    params = inspect.signature(Span.set_trace_metadata).parameters
    assert "client_name" not in params
    assert {"name", "tags"} <= set(params)


def test_monitoring_get_trace_return_is_non_optional():
    # get_trace never returns None: it returns a trace or raises. The resolved
    # return hint is the bare MonitoringTrace, not MonitoringTrace | None.
    import typing

    from tai42_contract.monitoring.models import MonitoringTrace
    from tai42_contract.monitoring.reader import MonitoringReader

    hints = typing.get_type_hints(MonitoringReader.get_trace)
    assert hints["return"] is MonitoringTrace


def test_get_trace_reads_the_payloads_unless_told_not_to():
    from tai42_contract.monitoring.reader import MonitoringReader

    with_payloads = inspect.signature(MonitoringReader.get_trace).parameters["with_payloads"]
    assert with_payloads.kind is inspect.Parameter.KEYWORD_ONLY
    assert with_payloads.default is True


def test_observation_carries_a_neutral_kind_and_typed_token_counts():
    from tai42_contract.monitoring import MonitoringObservation, SpanKind

    obs = MonitoringObservation(id="o1", kind=SpanKind.LLM, input_tokens=12, output_tokens=3, total_tokens=15)
    assert obs.kind is SpanKind.LLM
    assert (obs.input_tokens, obs.output_tokens, obs.total_tokens) == (12, 3, 15)
    assert set(MonitoringObservation.model_fields) == {
        "id",
        "trace_id",
        "parent_id",
        "kind",
        "name",
        "level",
        "status_message",
        "input",
        "output",
        "metadata",
        "model",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "start",
        "end",
    }


def test_observation_kind_accepts_only_the_neutral_kinds():
    import pydantic

    from tai42_contract.monitoring import MonitoringObservation

    assert MonitoringObservation.model_validate({"id": "o1", "kind": "TOOL"}).kind == "TOOL"
    with pytest.raises(pydantic.ValidationError):
        MonitoringObservation.model_validate({"id": "o1", "kind": "GENERATION"})


# -- MonitoringFilter range validation -----------------------------------------


def test_monitoring_filter_valid_ranges():
    f = MonitoringFilter(min_cost=1.0, max_cost=2.0, min_tokens=1, max_tokens=2, min_latency=0.1, max_latency=0.2)
    assert f.min_cost == 1.0


def test_monitoring_filter_empty_valid():
    assert MonitoringFilter().min_cost is None


def test_monitoring_filter_cost_inverted_raises():
    with pytest.raises(ValueError, match="min_cost"):
        MonitoringFilter(min_cost=2.0, max_cost=1.0)


def test_monitoring_filter_tokens_inverted_raises():
    with pytest.raises(ValueError, match="min_tokens"):
        MonitoringFilter(min_tokens=10, max_tokens=5)


def test_monitoring_filter_latency_inverted_raises():
    with pytest.raises(ValueError, match="min_latency"):
        MonitoringFilter(min_latency=2.0, max_latency=1.0)


def test_span_window_item_tags_available_defaults_true():
    from datetime import datetime

    from tai42_contract.monitoring.models import SpanWindowItem

    item = SpanWindowItem(id="x", start=datetime(2026, 1, 1))
    assert item.tags == []
    assert item.tags_available is True


def test_span_window_item_tags_unavailable_is_distinct_from_empty():
    from datetime import datetime

    from tai42_contract.monitoring.models import SpanWindowItem

    # 'unavailable' is not 'empty': tags_available=False marks a failed tag
    # fetch, while an empty tags list means the span is genuinely untagged.
    item = SpanWindowItem(id="x", start=datetime(2026, 1, 1), tags=[], tags_available=False)
    assert item.tags == []
    assert item.tags_available is False


_TRACE = "a" * 32
_SPAN = "b" * 16


def test_trace_context_with_a_trace_and_no_parent_is_refused():
    import pytest
    from pydantic import ValidationError

    from tai42_contract.monitoring import TraceContext

    with pytest.raises(ValidationError, match="names a trace id and a parent span id together, or neither"):
        TraceContext(trace_id=_TRACE)


def test_trace_context_with_a_parent_and_no_trace_is_refused():
    import pytest
    from pydantic import ValidationError

    from tai42_contract.monitoring import TraceContext

    with pytest.raises(ValidationError, match=f"got trace_id=None, parent_span_id='{_SPAN}'"):
        TraceContext(parent_span_id=_SPAN)


def test_trace_context_builds_with_both_ids_or_neither():
    from tai42_contract.monitoring import TraceContext

    both = TraceContext(trace_id=_TRACE, parent_span_id=_SPAN)
    assert (both.trace_id, both.parent_span_id) == (_TRACE, _SPAN)
    assert TraceContext().trace_id is None
    empty = TraceContext(trace_id="")
    assert empty.parent_span_id is None
