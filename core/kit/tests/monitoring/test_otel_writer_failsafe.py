"""``OtelWriter`` fail-safety and fork reset: a failing record is logged and counted, never raised."""

from __future__ import annotations

import logging
import os
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.environment_variables import OTEL_SDK_DISABLED
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from tai42_contract.monitoring import MonitoringExportHealth, MonitoringLevel, SpanKind

from tai42_kit.monitoring.otel import OtelWriter
from tai42_kit.monitoring.otel import attributes as attr
from tai42_kit.monitoring.otel._span import OtelSpan

from .conftest import finished


def _raise(*_: Any, **__: Any) -> None:
    raise RuntimeError("sdk broke")


@pytest.mark.parametrize("method", ["update", "set_trace_metadata", "end"])
def test_a_failing_span_method_is_logged_and_counted(writer: OtelWriter, caplog: pytest.LogCaptureFixture, method: str):
    span = writer.open_span(name="n", kind=SpanKind.CHAIN)
    assert isinstance(span, OtelSpan)
    otel = span._otel
    otel.set_attribute = _raise
    otel.set_attributes = _raise
    with caplog.at_level(logging.ERROR):
        if method == "update":
            span.update(output={"a": 1})
        elif method == "set_trace_metadata":
            span.set_trace_metadata(name="x")
        else:
            span.end()
    assert writer.export_health().records_failed == 1
    assert "sdk broke" in (writer.export_health().last_error or "")
    assert "failed for record 'n'" in caplog.text


def test_a_failing_open_is_counted_and_returns_an_inert_handle(writer: OtelWriter, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(writer, "_start", _raise)
    span = writer.open_span(name="n", kind=SpanKind.CHAIN)
    assert span.id == ""
    span.update(output=1)
    span.set_trace_metadata(name="n", tags=["t"])
    span.end()
    assert writer.export_health().records_failed == 1


def test_a_record_of_a_disabled_sdk_is_lost_logged_and_counted(
    writer: OtelWriter, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv(OTEL_SDK_DISABLED, "true")
    with caplog.at_level(logging.ERROR, logger="tai42_kit"):
        span = writer.open_span(name="n", kind=SpanKind.CHAIN)
    assert span.id == ""
    assert "monitoring open_span failed" in caplog.text
    assert writer.export_health().records_failed == 1


def test_a_failing_create_event_returns_none(writer: OtelWriter, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(writer, "_start", _raise)
    assert writer.create_event(name="e") is None


def test_a_failing_current_input_is_counted(writer: OtelWriter, monkeypatch: pytest.MonkeyPatch):
    with writer.start_span(name="n", kind=SpanKind.CHAIN):
        monkeypatch.setattr(OtelSpan, "set_input", _raise)
        writer.update_current_span(input_={"x": 1}, output={"y": 2})
    assert writer.export_health().records_failed == 1


def test_a_failing_attribution_stamp_is_counted(writer: OtelWriter, monkeypatch: pytest.MonkeyPatch):
    with writer.start_span(name="n", kind=SpanKind.CHAIN):
        monkeypatch.setattr(OtelSpan, "stamp_attribution", _raise)
        with writer.trace_attributes(name="t"):
            pass
    assert writer.export_health().records_failed == 1


def test_a_flush_that_times_out_is_logged(writer: OtelWriter, caplog: pytest.LogCaptureFixture):
    writer.open_span(name="n", kind=SpanKind.CHAIN).end()
    pipeline = writer._pipeline
    assert pipeline is not None
    pipeline.provider.force_flush = lambda *a, **k: False
    pipeline.meter_provider.force_flush = lambda *a, **k: False
    with caplog.at_level(logging.ERROR):
        writer.flush()
    assert "did not complete within the span processor's timeout" in caplog.text
    assert "did not collect the queue-drop count" in caplog.text


def test_a_process_change_resets_the_counts_and_builds_a_new_pipeline(
    writer: OtelWriter, exporter: InMemorySpanExporter
):
    writer.open_span(name="before", kind=SpanKind.CHAIN).end()
    writer._health.add_record_failed("in the parent")
    inherited = writer._pipeline
    writer._pid = -1  # as seen from a forked child
    assert writer.export_health() == MonitoringExportHealth()
    assert writer._pid == os.getpid()
    assert writer._inherited == [inherited]
    assert writer._pipeline is None
    writer.open_span(name="after", kind=SpanKind.CHAIN).end()
    assert writer._pipeline is not inherited
    writer.flush()
    assert "after" in [s.name for s in exporter.get_finished_spans()]


def test_the_at_fork_hook_resets_through_a_weak_reference(writer: OtelWriter):
    writer._pid = -1
    writer._reset_after_fork()
    assert writer._pid == os.getpid()
    writer._reset_after_fork()  # same process: nothing to reset
    assert writer._pid == os.getpid()


class _AcceptingSession:
    """A session whose every request is answered 200."""

    def request(self, **_: Any) -> Any:
        return SimpleNamespace(status_code=200, reason="OK")

    def close(self) -> None:
        pass


class _SendingExporter(InMemorySpanExporter):
    """An in-memory exporter that keeps a batch only when the wire exporter could send it."""

    def __init__(self) -> None:
        super().__init__()
        session: Any = _AcceptingSession()
        self._wire = OTLPSpanExporter(endpoint="http://127.0.0.1/v1/traces", session=session)

    def export(self, spans: Any) -> SpanExportResult:
        sent = self._wire.export(spans)
        return super().export(spans) if sent is SpanExportResult.SUCCESS else sent


def test_a_lone_surrogate_in_an_error_leaves_the_batch_whole():
    exporter = _SendingExporter()
    writer = OtelWriter(exporter=exporter)
    broken = writer.open_span(name="broken", kind=SpanKind.TOOL)
    broken.update(level=MonitoringLevel.ERROR, status_message="cannot read '\ud83d'")
    broken.end()
    writer.open_span(name="other", kind=SpanKind.TOOL).end()
    writer.flush()

    spans = {span.name: span for span in exporter.get_finished_spans()}
    assert set(spans) == {"broken", "other"}
    assert spans["broken"].status.description == "cannot read '\\ud83d'"
    assert (spans["broken"].attributes or {})[attr.STATUS_MESSAGE] == "cannot read '\\ud83d'"
    assert writer.export_health().records_failed == 0
    writer.shutdown()


@pytest.mark.parametrize(
    ("settings", "named"),
    [
        ({"OTEL_BSP_MAX_QUEUE_SIZE": "100"}, ["OTEL_BSP_MAX_QUEUE_SIZE", "OTEL_BSP_MAX_EXPORT_BATCH_SIZE"]),
        (
            {"OTEL_BSP_MAX_QUEUE_SIZE": "100", "OTEL_BSP_MAX_EXPORT_BATCH_SIZE": "512"},
            ["OTEL_BSP_MAX_QUEUE_SIZE", "OTEL_BSP_MAX_EXPORT_BATCH_SIZE"],
        ),
        ({"OTEL_BSP_MAX_QUEUE_SIZE": "0"}, ["OTEL_BSP_MAX_QUEUE_SIZE"]),
        ({"OTEL_BSP_SCHEDULE_DELAY": "0"}, ["OTEL_BSP_SCHEDULE_DELAY"]),
        ({"OTEL_BSP_MAX_EXPORT_BATCH_SIZE": "0"}, ["OTEL_BSP_MAX_EXPORT_BATCH_SIZE"]),
    ],
    ids=["queue alone", "queue below the batch", "queue 0", "delay 0", "batch 0"],
)
def test_a_batch_setting_the_sdk_refuses_is_refused_when_the_writer_is_made(
    monkeypatch: pytest.MonkeyPatch, settings: dict[str, str], named: list[str]
):
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    threads = threading.active_count()
    with pytest.raises(RuntimeError) as refused:
        OtelWriter(exporter=InMemorySpanExporter())
    assert [name for name in named if name not in str(refused.value)] == []
    assert threading.active_count() == threads


def test_a_queue_as_large_as_its_batch_records(monkeypatch: pytest.MonkeyPatch, exporter: InMemorySpanExporter):
    monkeypatch.setenv("OTEL_BSP_MAX_QUEUE_SIZE", "100")
    monkeypatch.setenv("OTEL_BSP_MAX_EXPORT_BATCH_SIZE", "100")
    writer = OtelWriter(exporter=exporter)
    writer.open_span(name="n", kind=SpanKind.CHAIN).end()
    assert [span.name for span in finished(writer, exporter)] == ["n"]
    writer.shutdown()
