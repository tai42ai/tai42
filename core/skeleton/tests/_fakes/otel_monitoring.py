"""A monitoring backend writing through a given ``OtelWriter``, reading nothing, and the spans such a writer exports."""

from __future__ import annotations

from typing import NamedTuple

from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from tai42_kit.monitoring.otel import OtelWriter

from tai42_skeleton.monitoring import NoOpMonitoring, NoOpReader


class OtelWriterMonitoring(NoOpMonitoring):
    def __init__(self, writer: OtelWriter) -> None:
        super().__init__()
        self._otel_writer = writer

    @property
    def writer(self) -> OtelWriter:
        return self._otel_writer

    @property
    def reader(self) -> NoOpReader:
        return self._reader


class OtelSpanCapture(NamedTuple):
    """An ``OtelWriter`` and the in-memory exporter it exports its spans to."""

    writer: OtelWriter
    exporter: InMemorySpanExporter
