"""``tai limits`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json

import httpx
import pytest

from .remote_harness import data_response, run_cli, visible

_PERSON = {
    "person": "usr-1",
    "override": {"max_open_sessions": 3},
    "defaults": {
        "max_open_sessions": 5,
        "max_agents": 20,
        "max_lifetime_seconds": 604800,
        "idle_shutdown_seconds": 1800,
        "network_reach": "open",
        "environment_reach": "custom",
        "disk_class": None,
    },
    "effective": {
        "max_open_sessions": 3,
        "max_agents": 20,
        "max_lifetime_seconds": 604800,
        "idle_shutdown_seconds": 1800,
        "network_reach": "open",
        "environment_reach": "custom",
        "disk_class": None,
    },
}


_MINE = {
    "max_open_sessions": {"limit": 5, "used": 3},
    "max_agents": {"limit": 20, "used": 0},
    "max_lifetime_seconds": 604800,
    "idle_shutdown_seconds": 1800,
    "network_reach": "tools-only",
    "environment_reach": "base",
    "disk_class": "fast",
}


def _answers_mine(request: httpx.Request) -> httpx.Response:
    assert (request.method, request.url.path) == ("GET", "/api/me/limits")
    return data_response(_MINE)


def test_limits_me_prints_each_counted_limit_as_used_of_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _answers_mine, ["limits", "me"])
    assert result.exit_code == 0, result.output
    header, _, *rows = result.output.splitlines()
    assert header.split() == ["field", "value"]
    assert [row.split(maxsplit=1) for row in map(str.rstrip, rows)] == [
        ["max_open_sessions", "3 of 5"],
        ["max_agents", "0 of 20"],
        ["max_lifetime_seconds", "604800"],
        ["idle_shutdown_seconds", "1800"],
        ["network_reach", "tools-only"],
        ["environment_reach", "base"],
        ["disk_class", "fast"],
    ]


def test_limits_me_json_is_the_raw_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _answers_mine, ["limits", "me"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == _MINE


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


@pytest.mark.parametrize(
    ("argv", "sent"),
    [
        (["--environment-reach", "base"], {"environment_reach": "base"}),
        (["--environment-reach", "custom"], {"environment_reach": "custom"}),
        (["--environment-reach", "default"], {"environment_reach": None}),
        (["--disk-class", "fast-ssd"], {"disk_class": "fast-ssd"}),
        (["--disk-class", "default"], {"disk_class": None}),
    ],
)
def test_limits_set_sends_the_environment_reach_and_the_disk_class_or_null_for_default(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], sent: dict
) -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("PUT", "/api/limits/usr-1")
        bodies.append(json.loads(request.content))
        return data_response(_PERSON)

    result = run_cli(monkeypatch, handler, ["limits", "set", "usr-1", *argv])
    assert result.exit_code == 0, result.output
    assert bodies == [sent]


@pytest.mark.parametrize(
    ("option", "setting"),
    [
        ("--max-open-sessions", "max_open_sessions"),
        ("--max-agents", "max_agents"),
        ("--max-lifetime-seconds", "max_lifetime_seconds"),
        ("--idle-shutdown-seconds", "idle_shutdown_seconds"),
    ],
)
@pytest.mark.parametrize(("value", "sent"), [("default", None), ("1", 1), (str(2**63 - 1), 2**63 - 1)])
def test_limits_set_sends_a_limit_s_number_or_null_for_default(
    monkeypatch: pytest.MonkeyPatch, option: str, setting: str, value: str, sent: int | None
) -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return data_response(_PERSON)

    result = run_cli(monkeypatch, handler, ["limits", "set", "usr-1", option, value])
    assert result.exit_code == 0, result.output
    assert bodies == [{setting: sent}]


def test_limits_set_refuses_a_value_the_settings_do_not_admit(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
        raise AssertionError("no request is sent")

    for argv in (
        ["--max-agents", "0"],
        ["--max-lifetime-seconds", str(2**63)],
        ["--idle-shutdown-seconds", "soon"],
        ["--network-reach", "closed"],
        ["--environment-reach", "any"],
        [],
    ):
        result = run_cli(monkeypatch, handler, ["limits", "set", "usr-1", *argv])
        assert result.exit_code == 2, (argv, result.output)


def test_limits_set_names_the_option_whose_value_it_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
        raise AssertionError("no request is sent")

    result = run_cli(monkeypatch, handler, ["limits", "set", "usr-1", "--max-open-sessions", "many"])
    assert result.exit_code == 2, result.output
    text = visible(result.output)
    assert "--max-open-sessions" in text
    assert "must be a whole number from 1 to 9223372036854775807, or default" in text
