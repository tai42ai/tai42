"""``tai sandbox`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json

import httpx
import pytest

from .remote_harness import data_response, run_cli

_INFO = {
    "present": True,
    "provider": "DockerSandbox",
    "module": "tai42_sandbox_docker.provider",
    "sessions": 2,
    "policy": {"egress": "egress", "isolation": "none", "scrub_transcript": False, "durable": True},
    "tiers_enforced": ["none", "internal", "egress"],
    "egress_allow_list": True,
    "prepared_environments": 3,
}


def _serving(info: dict[str, object]):
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", "/api/sandbox")
        return data_response(info)

    return handler


def test_sandbox_info_prints_the_read_whole_as_json(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _serving(_INFO), ["--json", "sandbox", "info"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == _INFO


def test_sandbox_info_prints_the_tiers_the_allow_list_fact_and_the_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _serving(_INFO), ["sandbox", "info"])
    assert result.exit_code == 0, result.output
    _header, _rule, *lines = result.output.splitlines()
    rows = dict(line.rstrip().split(maxsplit=1) for line in lines)
    assert rows["tiers_enforced"] == '["none", "internal", "egress"]'
    assert rows["egress_allow_list"] == "true"
    assert rows["prepared_environments"] == "3"
    assert rows["sessions"] == "2"
