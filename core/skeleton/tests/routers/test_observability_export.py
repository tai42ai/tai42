"""The trace export's text, written in pieces."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from starlette.responses import StreamingResponse
from tai42_contract.monitoring import MonitoringObservation, MonitoringTrace

from tai42_skeleton.routers import observability as router
from tai42_skeleton.routers.observability_export import write_trace_export
from tai42_skeleton.routers.observability_views import map_trace

from ._observability_reader import FakeMonitoringReader, install_monitoring_reader, observability_request, reads_trace

_T0 = datetime(2026, 7, 1, 12, tzinfo=UTC)
_VALUES: dict[str, Any] = {
    "none": None,
    "text": 'a\nb "quoted" \\ \u2028 \x01 é😀',
    "numbers": [1e-7, 1.0, 2**70, float("nan"), True],
    "empty": [{}, [], "", {"k": {}}],
    "nested": {"b": [{"a": [1, {"text": "\n    "}]}], "a": None},
    "not-json": {"at": _T0, "set": {1}},
}


def _span(name: str, value: Any) -> MonitoringObservation:
    return MonitoringObservation(id=name, trace_id="t1", start=_T0, input=value, output=[value], metadata={"m": value})


def _trace(*spans: MonitoringObservation) -> MonitoringTrace:
    return MonitoringTrace(
        id="t1", timestamp=_T0, tags=["é"], input=_VALUES["nested"], metadata={"k": []}, observations=list(spans)
    )


_TRACES = {
    "no-span": _trace(),
    **{name: _trace(_span(name, value)) for name, value in _VALUES.items()},
    "many-spans": _trace(*(_span(name, value) for name, value in _VALUES.items())),
}


@pytest.mark.parametrize("trace", _TRACES.values(), ids=_TRACES.keys())
def test_the_pieces_are_the_whole_text(trace: MonitoringTrace):
    text = b"".join(write_trace_export(trace))
    view = map_trace(trace)
    assert text == json.dumps(view, default=str).encode()
    assert b"\n" not in text
    # Compared by their text: a NaN equals no other NaN.
    assert repr(json.loads(text)) == repr(json.loads(json.dumps(view, default=str, indent=2)))


@pytest.mark.parametrize(("spans", "span_pieces"), [(0, 0), (1, 1), (15, 1), (16, 1), (17, 2), (33, 3)])
def test_a_piece_holds_sixteen_spans(spans: int, span_pieces: int):
    trace = _trace(*(_span(str(number), _VALUES["nested"]) for number in range(spans)))
    pieces = list(write_trace_export(trace))
    assert b"".join(pieces) == json.dumps(map_trace(trace), default=str).encode()
    assert len(pieces) == 2 + span_pieces


@pytest.mark.usefixtures("monitoring_registry_cleared", reads_trace.__name__)
async def test_the_export_is_sent_piece_by_piece():
    trace = _TRACES["many-spans"]
    install_monitoring_reader(FakeMonitoringReader()).traces_by_id["t1"] = trace
    response = await router.export_run_trace(observability_request("", trace_id="t1"))
    assert isinstance(response, StreamingResponse)
    assert [piece async for piece in response.body_iterator] == list(write_trace_export(trace))
