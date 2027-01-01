"""``tai limits`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json

import httpx
import pytest

from .remote_harness import data_response, error_response, run_cli, visible

_PERSON = {
    "person": "usr-1",
    "override": {"max_open_sessions": 3},
    "defaults": {
        "max_open_sessions": 5,
        "max_agents": 20,
        "max_lifetime_seconds": 604800,
        "max_publications": 20,
        "max_apps": 5,
        "max_publication_version_bytes": 268435456,
        "network_reach": "open",
        "environment_reach": "custom",
        "share_with_everyone": True,
        "publish_not_live": False,
    },
    "effective": {
        "max_open_sessions": 3,
        "max_agents": 20,
        "max_lifetime_seconds": 604800,
        "max_publications": 20,
        "max_apps": 5,
        "max_publication_version_bytes": 268435456,
        "network_reach": "open",
        "environment_reach": "custom",
        "share_with_everyone": True,
        "publish_not_live": False,
    },
}


_MINE = {
    "max_open_sessions": {"limit": 5, "used": 3},
    "max_agents": {"limit": 20, "used": 0},
    "max_lifetime_seconds": 604800,
    "max_publications": {"limit": 20, "used": 2},
    "max_apps": {"limit": 5, "used": 1},
    "max_publication_version_bytes": 268435456,
    "network_reach": "tools-only",
    "environment_reach": "base",
    "share_with_everyone": True,
    "publish_not_live": False,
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
        ["max_publications", "2 of 20"],
        ["max_apps", "1 of 5"],
        ["max_publication_version_bytes", "268435456"],
        ["network_reach", "tools-only"],
        ["environment_reach", "base"],
        ["share_with_everyone", "true"],
        ["publish_not_live", "false"],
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
        (["--share-with-everyone", "on"], {"share_with_everyone": True}),
        (["--share-with-everyone", "off"], {"share_with_everyone": False}),
        (["--publish-not-live", "on"], {"publish_not_live": True}),
        (["--publish-not-live", "off"], {"publish_not_live": False}),
    ],
)
def test_limits_set_sends_each_setting_as_named_and_null_for_default(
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
        ("--max-publications", "max_publications"),
        ("--max-apps", "max_apps"),
        ("--max-publication-version-bytes", "max_publication_version_bytes"),
    ],
)
def test_limits_set_sends_a_limit_s_number_or_null_for_default(
    monkeypatch: pytest.MonkeyPatch, option: str, setting: str
) -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return data_response(_PERSON)

    for value in ("default", "1", str(2**63)):
        result = run_cli(monkeypatch, handler, ["limits", "set", "usr-1", option, value])
        assert result.exit_code == 0, result.output
    assert bodies == [{setting: None}, {setting: 1}, {setting: 2**63}]


def test_limits_set_prints_the_maximum_the_server_refuses_a_limit_with(monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = "max_lifetime_seconds must be at most 3153600000"

    def handler(request: httpx.Request) -> httpx.Response:
        return error_response(refusal, 400)

    result = run_cli(monkeypatch, handler, ["limits", "set", "usr-1", "--max-lifetime-seconds", "3153600001"])
    assert result.exit_code == 1, result.output
    assert refusal in visible(result.output)


def test_limits_set_refuses_a_value_the_settings_do_not_admit(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
        raise AssertionError("no request is sent")

    for argv in (
        ["--max-agents", "0"],
        ["--max-lifetime-seconds", "-1"],
        ["--max-open-sessions", "soon"],
        ["--network-reach", "closed"],
        ["--environment-reach", "any"],
        ["--share-with-everyone", "maybe"],
        ["--max-publications", "0"],
        ["--max-apps", "none"],
        ["--max-publication-version-bytes", "1MB"],
        ["--publish-not-live", "default"],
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
    assert "must be a whole number from 1, or default" in text
