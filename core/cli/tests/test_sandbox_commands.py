"""``tai sandbox`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json

import httpx
import pytest

from .remote_harness import data_response, run_cli, visible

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


_PROFILES = {
    "items": [
        {
            "name": "small",
            "description": "",
            "owner": "alice",
            "visibility": "private",
            "shared_with": [],
            "enabled": True,
            "network": "none",
            "cpu": 0.5,
            "memory_mb": 512,
            "disk_class": "fast",
            "idle_seconds": 900,
        }
    ]
}


def _serving_profiles(request: httpx.Request) -> httpx.Response:
    assert (request.method, request.url.path) == ("GET", "/api/sandbox/profiles")
    return data_response(_PROFILES)


def test_sandbox_profiles_list_prints_the_answer_whole_as_json(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _serving_profiles, ["--json", "sandbox", "profiles", "list"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == _PROFILES


def test_sandbox_profiles_list_prints_each_profile_with_its_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _serving_profiles, ["sandbox", "profiles", "list"])
    assert result.exit_code == 0, result.output
    header, _rule, row = result.output.splitlines()
    assert dict(zip(header.split(), row.split(), strict=True)) == {
        "name": "small",
        "owner": "alice",
        "visibility": "private",
        "enabled": "true",
        "network": "none",
        "cpu": "0.5",
        "memory_mb": "512",
        "disk_class": "fast",
        "idle_seconds": "900",
    }


_PROFILE = _PROFILES["items"][0]


def _recording(method: str, path: str, bodies: list[object], answer: object = _PROFILE):
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == (method, path)
        bodies.append(json.loads(request.content) if request.content else None)
        return data_response(answer)

    return handler


def test_sandbox_profiles_get_reads_one_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    handler = _recording("GET", "/api/sandbox/profiles/small", [])
    result = run_cli(monkeypatch, handler, ["--json", "sandbox", "profiles", "get", "small"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == _PROFILE


@pytest.mark.parametrize(
    ("options", "sent"),
    [
        ([], {}),
        (
            [
                *("--description", "Short jobs", "--network", "none", "--cpu", "0.5", "--memory-mb", "512"),
                *("--disk-class", "fast", "--with", "bob", "--with", "role:ops"),
            ],
            {
                "description": "Short jobs",
                "network": "none",
                "cpu": 0.5,
                "memory_mb": 512,
                "disk_class": "fast",
                "with": ["bob", "role:ops"],
            },
        ),
    ],
)
def test_sandbox_profiles_create_sends_the_options_given(
    monkeypatch: pytest.MonkeyPatch, options: list[str], sent: dict[str, object]
) -> None:
    bodies: list[object] = []
    handler = _recording("POST", "/api/sandbox/profiles", bodies)
    argv = ["sandbox", "profiles", "create", "small", "--idle-seconds", "900", *options]
    result = run_cli(monkeypatch, handler, argv)
    assert result.exit_code == 0, result.output
    assert bodies == [{"name": "small", "idle_seconds": 900, **sent}]


@pytest.mark.parametrize(
    ("options", "sent"),
    [
        (["--memory-mb", "1024", "--unset", "cpu"], {"memory_mb": 1024, "cpu": None}),
        (["--idle-seconds", "60", "--description", ""], {"idle_seconds": 60, "description": ""}),
        (
            ["--network", "egress", "--cpu", "2", "--disk-class", "slow"],
            {"network": "egress", "cpu": 2, "disk_class": "slow"},
        ),
        (
            ["--unset", "network", "--unset", "cpu", "--unset", "memory-mb", "--unset", "disk-class"],
            {"network": None, "cpu": None, "memory_mb": None, "disk_class": None},
        ),
    ],
)
def test_sandbox_profiles_edit_sends_the_values_named_and_null_for_an_unset(
    monkeypatch: pytest.MonkeyPatch, options: list[str], sent: dict[str, object]
) -> None:
    bodies: list[object] = []
    handler = _recording("PUT", "/api/sandbox/profiles/small", bodies)
    result = run_cli(monkeypatch, handler, ["sandbox", "profiles", "edit", "small", *options])
    assert result.exit_code == 0, result.output
    assert bodies == [sent]


@pytest.mark.parametrize(
    ("option", "value"), [("network", "none"), ("cpu", "1"), ("memory-mb", "512"), ("disk-class", "fast")]
)
def test_sandbox_profiles_edit_refuses_a_value_beside_its_unset(
    monkeypatch: pytest.MonkeyPatch, option: str, value: str
) -> None:
    bodies: list[object] = []
    handler = _recording("PUT", "/api/sandbox/profiles/small", bodies)
    argv = ["sandbox", "profiles", "edit", "small", f"--{option}", value, "--unset", option]
    result = run_cli(monkeypatch, handler, argv)
    assert result.exit_code == 2, result.output
    assert f"pass either --{option} or --unset {option}, not both" in visible(result.output)
    assert bodies == []


def test_sandbox_profiles_delete_removes_one_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[object] = []
    handler = _recording("DELETE", "/api/sandbox/profiles/small", bodies, {"name": "small"})
    result = run_cli(monkeypatch, handler, ["sandbox", "profiles", "delete", "small"])
    assert result.exit_code == 0, result.output
    assert bodies == [None]
