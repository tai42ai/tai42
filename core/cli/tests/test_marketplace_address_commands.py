"""The ``tai marketplace`` acts on an MCP server's address, exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from .remote_harness import Handler, data_response, error_response, field_table, run_cli, visible

_ADDRESS = "https://mcp.example.com/mcp"
_FOUND = {
    "url": _ADDRESS,
    "resource": _ADDRESS,
    "resource_name": None,
    "issuer": "https://auth.example.com",
    "authorization_servers": ["https://auth.example.com", "https://other.example.com"],
    "registration_supported": False,
    "automatic_client": False,
    "scopes_supported": ["files.read"],
    "suggested_id": "mcp_example_com",
    "suggested_display_name": "mcp.example.com",
    "redirect_uri": "https://tai.example.com/callback",
}
_INSTALLED = {"ref": "team_tools", "version": "0.0.0", "package": None, "notes": [], "reload": None}
_PREVIEW = {"ref": "team_tools", "items": [], "collisions": [], "missing_env": [], "delivery": "descriptor"}
_NEXT = "Next: tai connections connect"

_ADDRESS_OPTIONS = [
    *("--name", "team_tools", "--display-name", "Team tools", "--description", "Shared"),
    *("--icon-url", "https://icons.example.com/t.png", "--category", "data"),
    *("--scope", "files.read", "--scope", "files.write"),
]
_ADDRESS_FIELDS = {
    "name": "team_tools",
    "display_name": "Team tools",
    "description": "Shared",
    "icon_url": "https://icons.example.com/t.png",
    "category": "data",
    "scopes": ["files.read", "files.write"],
}
_REF_OPTIONS = [
    *("--version", "1.2.3", "--mount", "relay=channels/relay"),
    *("--env", "RELAY_TOKEN=abc", "--secret", "RELAY_TOKEN", "--accept-public-routes"),
]
_REF_FIELDS = {
    "version": "1.2.3",
    "route_mounts": {"relay": "channels/relay"},
    "env": {"RELAY_TOKEN": "abc"},
    "secret_keys": ["RELAY_TOKEN"],
    "accept_public_routes": True,
}


def _recording(answer: dict[str, Any]) -> tuple[Handler, list[tuple[str, str, Any]]]:
    """A handler answering ``answer`` to every request, and the requests it got."""
    requests: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path, json.loads(request.content)))
        return data_response(answer)

    return handler, requests


@pytest.mark.parametrize("redirect_uri", ["https://tai.example.com/callback", None])
def test_discover_prints_what_the_look_up_found(monkeypatch: pytest.MonkeyPatch, redirect_uri: str | None) -> None:
    handler, requests = _recording({**_FOUND, "redirect_uri": redirect_uri})
    result = run_cli(monkeypatch, handler, ["marketplace", "discover", _ADDRESS])
    assert result.exit_code == 0, result.output
    assert requests == [("POST", "/api/marketplace/discover", {"address": _ADDRESS})]
    table = field_table(result.output)
    assert table.keys() == _FOUND.keys()
    assert table["suggested_id"] == "mcp_example_com"
    assert table["authorization_servers"] == '["https://auth.example.com", "https://other.example.com"]'
    assert table["redirect_uri"] == (redirect_uri or "")


def test_discover_json_prints_the_answer_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    handler, _ = _recording(_FOUND)
    result = run_cli(monkeypatch, handler, ["marketplace", "discover", _ADDRESS], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == _FOUND


def test_discover_prints_the_server_s_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = "the server publishes no sign-in metadata"
    result = run_cli(monkeypatch, lambda _request: error_response(refusal, 400), ["marketplace", "discover", _ADDRESS])
    assert result.exit_code == 1
    assert refusal in visible(result.output)


@pytest.mark.parametrize("address", [_ADDRESS, "http://127.0.0.1:9000/mcp"])
def test_install_from_an_address_sends_only_what_was_given(monkeypatch: pytest.MonkeyPatch, address: str) -> None:
    handler, requests = _recording(_INSTALLED)
    result = run_cli(monkeypatch, handler, ["marketplace", "install", address])
    assert result.exit_code == 0, result.output
    assert requests == [("POST", "/api/marketplace/install", {"address": address})]
    assert result.output.splitlines()[-1] == f"{_NEXT} team_tools"


def test_install_from_an_address_sends_every_option(monkeypatch: pytest.MonkeyPatch) -> None:
    handler, requests = _recording(_INSTALLED)
    result = run_cli(monkeypatch, handler, ["marketplace", "install", _ADDRESS, *_ADDRESS_OPTIONS])
    assert result.exit_code == 0, result.output
    assert requests == [("POST", "/api/marketplace/install", {"address": _ADDRESS, **_ADDRESS_FIELDS})]


def test_install_json_prints_the_answer_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    handler, _ = _recording(_INSTALLED)
    result = run_cli(monkeypatch, handler, ["marketplace", "install", _ADDRESS], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == _INSTALLED


def test_install_by_ref_names_no_next_step(monkeypatch: pytest.MonkeyPatch) -> None:
    handler, _ = _recording({"ref": "acme/relay"})
    result = run_cli(monkeypatch, handler, ["marketplace", "install", "acme/relay"])
    assert result.exit_code == 0, result.output
    assert _NEXT not in result.output


@pytest.mark.parametrize(("form", "target"), [("ref", "acme/relay"), ("address", _ADDRESS)])
def test_dry_run_previews_with_every_option_given(monkeypatch: pytest.MonkeyPatch, form: str, target: str) -> None:
    handler, requests = _recording(_PREVIEW)
    result = run_cli(
        monkeypatch, handler, ["marketplace", "install", target, "--dry-run", *_ADDRESS_OPTIONS, *_REF_OPTIONS]
    )
    assert result.exit_code == 0, result.output
    body = {form: target, **_ADDRESS_FIELDS, **_REF_FIELDS}
    assert requests == [("POST", "/api/marketplace/install/preview", body)]
    assert "delivery: descriptor" in result.output
    assert _NEXT not in result.output


@pytest.mark.parametrize(
    ("target", "options", "refusal"),
    [
        (_ADDRESS, ["--version", "1.2.3"], "version is not taken with address"),
        (_ADDRESS, ["--env", "K=V"], "env is not taken with address"),
        ("acme/relay", ["--name", "team_tools"], "name is not taken with ref"),
    ],
)
def test_an_option_of_the_other_form_is_refused_by_the_server(
    monkeypatch: pytest.MonkeyPatch, target: str, options: list[str], refusal: str
) -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return error_response(refusal, 400)

    result = run_cli(monkeypatch, handler, ["marketplace", "install", target, *options])
    assert result.exit_code == 1
    assert refusal.split(" ", 1)[0] in bodies[0]
    assert refusal in visible(result.output)
    assert _NEXT not in result.output


def test_uninstall_takes_the_name_an_address_install_gave(monkeypatch: pytest.MonkeyPatch) -> None:
    handler, requests = _recording({"ref": "team_tools", "uninstalled": True})
    result = run_cli(monkeypatch, handler, ["marketplace", "uninstall", "team_tools"])
    assert result.exit_code == 0, result.output
    assert requests == [("POST", "/api/marketplace/uninstall", {"ref": "team_tools"})]


@pytest.mark.parametrize(
    ("verb", "text"),
    [
        (
            "discover",
            "Look up an MCP server by its address before installing it: where it signs in and what an install "
            "from it takes.",
        ),
        ("install", "Install a marketplace plugin by ref, or an MCP server by its address."),
        ("uninstall", "Uninstall an installed plugin, or an MCP server added by its address."),
    ],
)
def test_help_names_the_act(monkeypatch: pytest.MonkeyPatch, verb: str, text: str) -> None:
    handler, requests = _recording({})
    result = run_cli(monkeypatch, handler, ["marketplace", verb, "--help"])
    assert result.exit_code == 0, result.output
    assert text in visible(result.output)
    assert requests == []


def test_the_next_line_s_ref_is_stripped_of_control_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    handler, _ = _recording({**_INSTALLED, "ref": "team\x07_tools\x9b"})
    result = run_cli(monkeypatch, handler, ["marketplace", "install", _ADDRESS])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[-1] == f"{_NEXT} team_tools"
