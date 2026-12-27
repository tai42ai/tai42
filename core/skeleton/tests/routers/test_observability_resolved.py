"""Observability router: one span's resolved value, and the trace export with references resolved.

The operation and the handlers run directly over a fake in-memory reader installed through the monitoring
registry."""

from __future__ import annotations

import json
from urllib.parse import urlencode

import pytest
from tai42_contract.monitoring import MonitoringObservation, MonitoringReadNotSupportedError, MonitoringTrace

from tai42_skeleton.routers import observability as router
from tai42_skeleton.routers.observability_views import map_trace

from .._http_responses import response_data, response_json, sent_body
from ._observability_reader import FakeMonitoringReader, install_monitoring_reader, observability_request, reads_trace

pytestmark = pytest.mark.usefixtures("monitoring_registry_cleared", reads_trace.__name__)


# -- GET /api/observability/runs/{trace_id}/spans/{span_id}/resolved -----------------------


def _ref(span_id: str, field: str, pointer: str = "") -> dict:
    return {"$tai42_ref": {"span_id": span_id, "field": field, "pointer": pointer}}


def _install_reference_trace() -> FakeMonitoringReader:
    reader = install_monitoring_reader(FakeMonitoringReader())
    reader.traces_by_id["t1"] = MonitoringTrace(
        id="t1",
        observations=[
            MonitoringObservation(id="a", output={"value": {"deep": "origin"}, "list": [1, 2]}),
            MonitoringObservation(id="m", output={"outputs": {"n": _ref("a", "output", "/value")}}),
            MonitoringObservation(
                id="b", input={"from_a": _ref("a", "output", "/value/deep"), "via": _ref("m", "output")}
            ),
            MonitoringObservation(id="lost", input={"gone": _ref("absent", "output")}),
        ],
    )
    return reader


async def _resolved(**query) -> tuple[int, dict]:
    from tai42_contract.errors import OperationError

    from tai42_skeleton.operations.observability import ResolvedSpanValueQuery, get_resolved_span_value

    params = ResolvedSpanValueQuery.model_validate(query)
    path = {"trace_id": query.pop("trace_id", "t1"), "span_id": query.pop("span_id", "b")}
    try:
        return 200, await get_resolved_span_value(**path, field=params.field, pointer=params.pointer)
    except OperationError as exc:
        return exc.status, {"error": exc.message}


async def test_resolved_value_resolves_every_reference():
    _install_reference_trace()
    status, body = await _resolved(field="input")
    assert status == 200
    assert body == {
        "traceId": "t1",
        "spanId": "b",
        "field": "input",
        "pointer": "",
        "value": {"from_a": "origin", "via": {"outputs": {"n": {"deep": "origin"}}}},
    }


async def test_resolved_value_at_a_pointer_runs_through_a_reference_on_the_way():
    _install_reference_trace()
    status, body = await _resolved(field="input", pointer="/via/outputs/n/deep")
    assert status == 200
    assert body["value"] == "origin"


def test_resolved_value_pointer_must_be_rfc6901():
    from pydantic import ValidationError

    from tai42_skeleton.operations.observability import ResolvedSpanValueQuery

    with pytest.raises(ValidationError, match="pointer must be empty or start with '/'"):
        ResolvedSpanValueQuery.model_validate({"field": "input", "pointer": "via"})
    with pytest.raises(ValidationError):
        ResolvedSpanValueQuery.model_validate({"field": "metadata"})


async def test_resolved_value_route_answers_422_on_a_bad_pointer():
    _install_reference_trace()
    resp = await router.get_resolved_span_value(
        observability_request(urlencode({"field": "input", "pointer": "via"}), trace_id="t1", span_id="b")
    )
    assert resp.status_code == 422


async def test_resolved_value_route_answers_200():
    _install_reference_trace()
    resp = await router.get_resolved_span_value(
        observability_request(urlencode({"field": "input", "pointer": "/from_a"}), trace_id="t1", span_id="b")
    )
    assert resp.status_code == 200
    assert response_data(resp)["value"] == "origin"


@pytest.mark.parametrize(("trace_id", "span_id"), [("t1", "nope"), ("missing", "b")])
async def test_resolved_value_unknown_span_or_trace_is_404(trace_id: str, span_id: str):
    _install_reference_trace()
    status, body = await _resolved(field="input", trace_id=trace_id, span_id=span_id)
    assert (status, body) == (404, {"error": "Run span not found"})


async def test_resolved_value_unresolved_reference_is_502():
    _install_reference_trace()
    status, body = await _resolved(field="input", span_id="lost")
    assert status == 502
    assert body["error"].endswith("(not yet available or lost)")


async def test_resolved_value_missing_pointer_is_502():
    _install_reference_trace()
    status, body = await _resolved(field="input", pointer="/nope")
    assert status == 502
    assert "names a path the record does not hold" in body["error"]


async def test_resolved_value_read_not_supported_is_501():
    reader = _install_reference_trace()
    reader.get_trace_error = MonitoringReadNotSupportedError("write-only backend")
    status, _ = await _resolved(field="input")
    assert status == 501


async def test_export_trace_resolves_references_on_request():
    _install_reference_trace()
    resp = await router.export_run_trace(observability_request(urlencode({"resolve": "true"}), trace_id="t1"))
    assert resp.status_code == 502  # the "lost" span's reference cannot resolve
    reader = install_monitoring_reader(FakeMonitoringReader())
    origin = MonitoringObservation(id="a", output={"v": 1})
    trace = MonitoringTrace(
        id="t1",
        input=_ref("a", "output", "/v"),
        observations=[origin, MonitoringObservation(id="b", input=_ref("a", "output", "/v"))],
    )
    reader.traces_by_id["t1"] = trace
    resp = await router.export_run_trace(observability_request(urlencode({"resolve": "true"}), trace_id="t1"))
    assert resp.status_code == 200
    expected = trace.model_copy(update={"observations": [origin, MonitoringObservation(id="b", input=1)]})
    assert await sent_body(resp) == json.dumps(map_trace(expected), default=str).encode()
    assert (reader.trace_reads, reader.observation_reads) == ([True], [])
    plain = await router.export_run_trace(observability_request("", trace_id="t1"))
    spans = json.loads(await sent_body(plain))["spans"]
    assert next(s for s in spans if s["id"] == "b")["input"] == _ref("a", "output", "/v")


async def test_export_trace_refuses_a_bad_resolve_value():
    _install_reference_trace()
    resp = await router.export_run_trace(observability_request(urlencode({"resolve": "maybe"}), trace_id="t1"))
    assert resp.status_code == 400
    assert response_json(resp) == {
        "error": "invalid query parameters",
        "fields": [{"loc": ["resolve"], "type": "bool_parsing"}],
    }


@pytest.mark.parametrize("value", ["True", "1", "yes", "on"])
async def test_export_trace_reads_resolve_as_the_boolean_the_query_model_declares(value):
    # The export's query model declares ``resolve`` a boolean, and the published OpenAPI
    # carries it as one: every spelling of true that boolean accepts resolves the export.
    reader = install_monitoring_reader(FakeMonitoringReader())
    reader.traces_by_id["t1"] = MonitoringTrace(
        id="t1",
        observations=[
            MonitoringObservation(id="a", output={"v": 1}),
            MonitoringObservation(id="b", input=_ref("a", "output", "/v")),
        ],
    )
    resp = await router.export_run_trace(observability_request(urlencode({"resolve": value}), trace_id="t1"))
    assert resp.status_code == 200
    spans = json.loads(await sent_body(resp))["spans"]
    assert next(s for s in spans if s["id"] == "b")["input"] == 1


@pytest.mark.parametrize("value", ["False", "0", "no", "off"])
async def test_export_trace_leaves_references_for_a_false_resolve(value):
    reader = install_monitoring_reader(FakeMonitoringReader())
    reader.traces_by_id["t1"] = MonitoringTrace(
        id="t1",
        observations=[
            MonitoringObservation(id="a", output={"v": 1}),
            MonitoringObservation(id="b", input=_ref("a", "output", "/v")),
        ],
    )
    resp = await router.export_run_trace(observability_request(urlencode({"resolve": value}), trace_id="t1"))
    assert resp.status_code == 200
    spans = json.loads(await sent_body(resp))["spans"]
    assert next(s for s in spans if s["id"] == "b")["input"] == _ref("a", "output", "/v")
