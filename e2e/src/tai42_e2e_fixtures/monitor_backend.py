"""A fixture monitoring backend that records span opens, events, run attribution, and span cost.

Every outermost dispatch opens its ``run`` span through the active writer and holds it
current, so a span opened under it belongs to the run's trace (the ``monitor`` builtin tool
extension suppresses itself there). The shared run chokepoint (``ToolBinding.run_tool``)
wraps a run in ``attribute_run`` (over ``trace_attributes``) so the run's spans open INSIDE
the ambient ``RunAttribution`` scope, and a tool may open a span of its own through the
active writer and report model cost on it via ``Span.update(usage=...)``; an event is posted
onto a trace by its ids. With the default no-op backend all four go nowhere observable, so
this fixture backend makes them visible OFFLINE by RPUSHing a record onto a harness probe
channel a spec reads back through ``stack.records``:

* ``e2e:rec:monitor_spans`` — one record per opened span (its input encoded by the kit
  encoder, so a ``SecretValue`` reads ``[secret]`` exactly as a real writer records it),
  STAMPED with the active run attribution (tags/metadata) when a ``trace_attributes`` block
  is entered, so a spec proves the span fell INSIDE the attribution scope (not merely that
  the scope was entered).
* ``e2e:rec:monitor_events`` — one record per event, with the trace and the span it was posted under.
* ``e2e:rec:trace_attrs`` — one record per entered ``trace_attributes`` block.
* ``e2e:rec:span_cost`` — one record per ``Span.update(usage=...)`` cost emission, stamped with
  the run attribution its span opened under, so a spec proves whose cost it is.

The writer declares itself recording, so the kit's monitoring callbacks are bound on
fixture-backed stacks exactly as on real ones. ``current_trace_id`` reports an active trace
while an activated span is open OR when the stack opts in via ``E2E_MONITOR_ACTIVE_TRACE`` —
the opt-in opens the platform's trace-guarded spans (checkpoint store waits, a call's second attempt,
MCP calls, channel sends) and makes the ``monitor`` extension step aside; cost and the
attribution wrap record whether a trace is active or not. It stays a thin honest
recorder — never a second full monitoring implementation. A manifest activates it via
``monitoring_module``.
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import datetime
from typing import Any

import redis
from tai42_contract.app import tai42_app
from tai42_contract.monitoring import DEFAULT_LEVEL, MonitoringLevel, Span, SpanKind, TokenUsage, TraceContext
from tai42_kit.monitoring import encode_payload
from tai42_skeleton.monitoring.noop import NoOpMonitoring, NoOpSpan, NoOpWriter

# The probe lists the harness reads records off (logical DB 0), mirroring the ``e2e:rec:{key}``
# shape the ``e2e_record`` tool writes.
_SPAN_RECORD_KEY = "e2e:rec:monitor_spans"
_EVENT_RECORD_KEY = "e2e:rec:monitor_events"
_TRACE_ATTRS_KEY = "e2e:rec:trace_attrs"
_SPAN_COST_KEY = "e2e:rec:span_cost"

# The constant ids ``current_trace_id`` / ``current_span_id`` report for an active recording
# trace — a fixture recorder needs only presence/absence, never a real OTel id.
_RECORDING_TRACE_ID = "e2e-rec-trace"
_RECORDING_SPAN_ID = "0000000000e2e000"

# The opt-in that makes ``current_trace_id`` report an active trace unconditionally, so the
# platform's trace-guarded spans open with no activated span.
_ACTIVE_TRACE_ENV = "E2E_MONITOR_ACTIVE_TRACE"

# The active run attribution for the current task, set while a ``trace_attributes`` block is
# entered; a span open stamps it onto each span record opened inside the block. A ContextVar
# (not a plain stack) so concurrent runs never cross-attribute.
_active_attribution: ContextVar[dict[str, Any] | None] = ContextVar("tai42_e2e_active_attribution", default=None)
# The activated spans and the lineages made current (``use_trace_context``) of the current task;
# an open span or a lineage IS an active trace. An ended span stays listed (an end in another
# context cannot restore this one) but no longer counts.
_activations: ContextVar[tuple[_RecordingSpan | TraceContext, ...]] = ContextVar("tai42_e2e_activations", default=())


def _push(key: str, record: dict[str, Any]) -> None:
    client = redis.Redis.from_url(os.environ["E2E_PROBE_REDIS_URL"])
    try:
        client.rpush(key, json.dumps(record))
    finally:
        client.close()


def _truthy(value: str | None) -> bool:
    return value is not None and value.strip().lower() in {"1", "true", "yes", "on"}


def _span_active() -> bool:
    return any(isinstance(entry, TraceContext) or not entry.ended for entry in _activations.get())


class _RecordingSpan(NoOpSpan):
    """A span handle that records its cost emission — the one seam a generation span drives."""

    def __init__(self, *, name: str, kind: SpanKind, attribution: dict[str, Any] | None) -> None:
        self._name = name
        self._kind = kind
        self._attribution = attribution
        self.ended = False
        self._token: Token[tuple[_RecordingSpan | TraceContext, ...]] | None = None

    @property
    def id(self) -> str:
        return _RECORDING_SPAN_ID

    def activate(self) -> None:
        self._token = _activations.set((*_activations.get(), self))

    def update(
        self,
        *,
        output: Any = None,
        model: str | None = None,
        usage: TokenUsage | None = None,
        metadata: dict[str, Any] | None = None,
        level: MonitoringLevel | None = None,
        status_message: str | None = None,
    ) -> None:
        if usage is not None:
            record = {
                "name": self._name,
                "kind": self._kind.value,
                "usage": usage.model_dump(),
                "attribution": self._attribution,
            }
            _push(_SPAN_COST_KEY, record)

    def end(self, *, end_time: datetime | None = None) -> None:
        self.ended = True
        token, self._token = self._token, None
        if token is not None:
            # Ended in another context than the one that activated it: ``ended`` keeps it inert.
            with contextlib.suppress(ValueError):
                _activations.reset(token)


class _RecordingWriter(NoOpWriter):
    """A writer that records span opens, events, trace attribution, and span cost (and nothing else)."""

    def open_span(
        self,
        *,
        name: str,
        kind: SpanKind,
        trace_context: TraceContext | None = None,
        input_: Any = None,
        model: str | None = None,
        model_parameters: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        start_time: datetime | None = None,
        activate: bool = False,
    ) -> Span:
        attribution = _active_attribution.get()
        record = {
            "name": name,
            "kind": kind.value,
            "input": encode_payload(input_),
            # The active run attribution when this span opened, or ``None`` — so a spec proves
            # the span fell INSIDE the attribution scope, not merely that the scope was entered.
            "attribution": attribution,
        }
        _push(_SPAN_RECORD_KEY, record)
        span = _RecordingSpan(name=name, kind=kind, attribution=attribution)
        if activate:
            span.activate()
        return span

    @contextmanager
    def start_span(
        self,
        *,
        name: str,
        kind: SpanKind,
        trace_context: TraceContext | None = None,
        input_: Any = None,
        model: str | None = None,
        model_parameters: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Iterator[Span]:
        span = self.open_span(
            name=name,
            kind=kind,
            trace_context=trace_context,
            input_=input_,
            model=model,
            model_parameters=model_parameters,
            metadata=metadata,
            activate=True,
        )
        try:
            yield span
        finally:
            span.end()

    def create_event(
        self,
        *,
        name: str,
        level: MonitoringLevel = DEFAULT_LEVEL,
        trace_context: TraceContext | None = None,
        input_: Any = None,
        output: Any = None,
        status_message: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        record = {
            "name": name,
            "level": level.value,
            "input": encode_payload(input_),
            "trace_id": None if trace_context is None else trace_context.trace_id,
            "parent_span_id": None if trace_context is None else trace_context.parent_span_id,
        }
        _push(_EVENT_RECORD_KEY, record)

    @contextmanager
    def use_span(self, span: Span) -> Iterator[None]:
        if not isinstance(span, _RecordingSpan):
            yield
            return
        token = _activations.set((*_activations.get(), span))
        try:
            yield
        finally:
            _activations.reset(token)

    @contextmanager
    def use_trace_context(self, trace_context: TraceContext) -> Iterator[None]:
        token = _activations.set((*_activations.get(), trace_context))
        try:
            yield
        finally:
            _activations.reset(token)

    @contextmanager
    def trace_attributes(
        self,
        *,
        name: str | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        user_id: str | None = None,
        session_id: str | None = None,
    ) -> Iterator[None]:
        # Record the two identity dimensions alongside tags/metadata so a spec can
        # prove a run's person/thread attribution reached the writer, not just its tags.
        attribution = {
            "name": name,
            "tags": list(tags or []),
            "metadata": dict(metadata or {}),
            "user_id": user_id,
            "session_id": session_id,
        }
        _push(_TRACE_ATTRS_KEY, attribution)
        token = _active_attribution.set(attribution)
        try:
            yield
        finally:
            _active_attribution.reset(token)

    def current_trace_id(self) -> str | None:
        if _span_active() or _truthy(os.environ.get(_ACTIVE_TRACE_ENV)):
            return _RECORDING_TRACE_ID
        return None

    def current_span_id(self) -> str | None:
        return _RECORDING_SPAN_ID if _span_active() else None

    def is_recording(self) -> bool:
        return True


class _RecordingMonitoring(NoOpMonitoring):
    def __init__(self) -> None:
        super().__init__()
        self._writer = _RecordingWriter()

    @property
    def writer(self) -> _RecordingWriter:
        return self._writer


@tai42_app.monitoring.register_monitoring
def build_recording_monitoring() -> _RecordingMonitoring:
    return _RecordingMonitoring()
