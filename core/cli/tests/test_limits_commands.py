"""``tai limits`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json

import httpx
import pytest

from .remote_harness import data_response, run_cli

_PERSON = {
    "person": "usr-1",
    "override": {"max_open_sessions": 3},
    "defaults": {
        "max_open_sessions": 5,
        "max_agents": 20,
        "max_lifetime_seconds": 604800,
        "idle_shutdown_seconds": 1800,
        "network_reach": "open",
    },
    "effective": {
        "max_open_sessions": 3,
        "max_agents": 20,
        "max_lifetime_seconds": 604800,
        "idle_shutdown_seconds": 1800,
        "network_reach": "open",
    },
}


def test_limits_me_reads_the_caller_s_figures(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", "/api/me/limits")
        return data_response(
            {
                "max_open_sessions": {"limit": 5, "used": 3},
                "max_agents": {"limit": 20, "used": 1},
                "max_lifetime_seconds": 604800,
                "idle_shutdown_seconds": 1800,
                "network_reach": "tools-only",
            }
        )

    result = run_cli(monkeypatch, handler, ["--json", "limits", "me"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["network_reach"] == "tools-only"


def test_limits_get_names_the_person_as_one_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.raw_path) == ("GET", b"/api/limits/oidc%3Aidp%2Fsub")
        return data_response(_PERSON)

    result = run_cli(monkeypatch, handler, ["--json", "limits", "get", "oidc:idp/sub"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["person"] == "usr-1"


def test_limits_set_sends_only_the_settings_named(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("PUT", "/api/limits/usr-1")
        assert json.loads(request.content) == {"max_open_sessions": 3, "network_reach": "tools-only"}
        return data_response(_PERSON)

    result = run_cli(
        monkeypatch,
        handler,
        ["limits", "set", "usr-1", "--max-open-sessions", "3", "--network-reach", "tools-only"],
    )
    assert result.exit_code == 0, result.output


def test_limits_set_network_reach_default_clears_it(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"network_reach": None, "max_agents": 4}
        return data_response(_PERSON)

    result = run_cli(
        monkeypatch, handler, ["limits", "set", "usr-1", "--max-agents", "4", "--network-reach", "default"]
    )
    assert result.exit_code == 0, result.output


def test_limits_set_refuses_a_value_the_settings_do_not_admit(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
        raise AssertionError("no request is sent")

    for argv in (["--max-agents", "0"], ["--max-lifetime-seconds", str(2**63)], ["--network-reach", "closed"], []):
        result = run_cli(monkeypatch, handler, ["limits", "set", "usr-1", *argv])
        assert result.exit_code == 2, (argv, result.output)
