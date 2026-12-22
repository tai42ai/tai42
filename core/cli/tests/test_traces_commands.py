"""``tai traces`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json

import httpx
import pytest

from .remote_harness import DOWNLOAD_BODIES, data_response, error_response, run_cli


def test_traces_get_full_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/observability/runs/trace_abc/trace"
        return data_response({"traceId": "trace_abc", "spans": []})

    result = run_cli(monkeypatch, handler, ["traces", "get", "trace_abc"])
    assert result.exit_code == 0, result.output
    assert "trace_abc" in result.output


@pytest.mark.parametrize(
    "argv",
    [
        ["traces", "get", "t1"],
        ["traces", "get", "t1", "--export"],
        ["traces", "value", "t1", "s1"],
        ["traces", "outline", "t1"],
    ],
)
def test_traces_readers_print_the_server_refusal_of_a_trace_not_the_callers(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("trace t1 is not yours or does not exist", 404)

    result = run_cli(monkeypatch, handler, argv)
    assert result.exit_code != 0
    assert "trace t1 is not yours or does not exist" in result.output


def test_traces_get_export_downloads_raw(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/observability/runs/trace_abc/trace/export"
        return httpx.Response(200, json={"traceId": "trace_abc"}, headers={"content-type": "application/json"})

    result = run_cli(monkeypatch, handler, ["traces", "get", "trace_abc", "--export"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"traceId": "trace_abc"}


@pytest.mark.parametrize("body", DOWNLOAD_BODIES.values(), ids=DOWNLOAD_BODIES)
def test_traces_get_export_writes_the_bytes_the_server_sent(monkeypatch: pytest.MonkeyPatch, body: bytes) -> None:
    result = run_cli(monkeypatch, lambda r: httpx.Response(200, content=body), ["traces", "get", "t1", "--export"])
    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == body


def test_traces_value_reads_one_resolved_field(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/observability/runs/trace_abc/spans/span_1/resolved"
        assert dict(request.url.params) == {"field": "output", "pointer": "/outputs/n"}
        return data_response(
            {"traceId": "trace_abc", "spanId": "span_1", "field": "output", "pointer": "/outputs/n", "value": "v"}
        )

    result = run_cli(
        monkeypatch, handler, ["traces", "value", "trace_abc", "span_1", "--field", "output", "--pointer", "/outputs/n"]
    )
    assert result.exit_code == 0, result.output
    assert "/outputs/n" in result.output


def test_traces_value_defaults_to_the_whole_input(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert dict(request.url.params) == {"field": "input"}
        return data_response({"traceId": "t", "spanId": "s", "field": "input", "pointer": "", "value": 1})

    result = run_cli(monkeypatch, handler, ["traces", "value", "t", "s"])
    assert result.exit_code == 0, result.output


def test_traces_outline_reads_the_span_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/observability/runs/t1/trace/outline"
        return data_response({"traceId": "t1", "spans": [{"id": "s1", "parentId": None, "kind": "TOOL"}]})

    result = run_cli(monkeypatch, handler, ["traces", "outline", "t1"])
    assert result.exit_code == 0, result.output
    assert "s1" in result.output


def test_traces_capabilities_reads_the_backend_declaration(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/observability/capabilities"
        return data_response({"metrics": {"measures": ["count"], "dimensions": []}})

    result = run_cli(monkeypatch, handler, ["traces", "capabilities"])
    assert result.exit_code == 0, result.output
    assert "measures" in result.output
