"""``tai doors`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json

import httpx
import pytest

from .remote_harness import data_response, error_response, run_cli

_LISTING = {
    "doors": [
        {
            "name": "api:presets",
            "identity": "caller",
            "thread": "one-shot",
            "may_start": ["tool-run"],
            "studio_page": "presets",
            "owner": "acme.routers.presets",
        },
        {
            "name": "health",
            "identity": "public",
            "thread": "none",
            "may_start": [],
            "studio_page": None,
            "owner": "acme.routers.health",
        },
    ]
}


def test_doors_list_tabulates_every_declaration_field(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/doors"
        assert request.headers["x-api-key"] == "test-key"
        return data_response(_LISTING)

    result = run_cli(monkeypatch, handler, ["doors", "list"])
    assert result.exit_code == 0, result.output
    header = result.output.splitlines()[0]
    assert header.split() == ["name", "identity", "thread", "may_start", "studio_page", "owner"]
    assert "api:presets" in result.output
    assert "acme.routers.health" in result.output


def test_doors_list_json_carries_the_declarations(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response(_LISTING)

    result = run_cli(monkeypatch, handler, ["doors", "list"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == _LISTING


def test_doors_list_error_surfaces(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("boom", 500)

    result = run_cli(monkeypatch, handler, ["doors", "list"])
    assert result.exit_code != 0
    assert "boom" in result.output
