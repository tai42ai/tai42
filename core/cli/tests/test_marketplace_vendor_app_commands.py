"""``tai marketplace connector vendor-app`` exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import click
import httpx
import pytest
import typer
from typer.main import get_command

from tai42_cli import app as app_module
from tai42_cli.commands import marketplace_vendor_app

from .remote_harness import Handler, data_response, error_response, run_cli, visible

_GROUP = ["marketplace", "connector", "vendor-app"]
_ROUTE = "/api/marketplace/items/team_tools/connectors/remote/vendor-app"
_SECRET = "s3cret-value"
_VIEW = {
    "client_id": "app",
    "token_endpoint_auth_method": "client_secret_basic",
    "issuer": "https://auth.example.com",
    "secret_set": True,
}
_DISCOVERY = {
    "authorization_servers": ["https://auth.example.com"],
    "redirect_uri": "https://tai.example.com/callback",
    "client_set": False,
}


@pytest.fixture(autouse=True)
def _mounted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A root with the real callback and the group mounted at its path under ``marketplace``."""
    marketplace = typer.Typer(name="marketplace")
    marketplace.add_typer(marketplace_vendor_app.app, name="connector")
    root = typer.Typer(name="tai", cls=app_module.TaiCLIGroup)
    root.callback()(app_module.main)
    root.add_typer(marketplace, name="marketplace")
    command = cast(click.Group, get_command(root))
    app_module.inject_json_flag(command)
    monkeypatch.setattr(app_module, "app", command)


def _capture(seen: dict[str, Any], answer: dict[str, Any]) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        seen["request"] = (request.method, request.url.raw_path.decode())
        seen["body"] = json.loads(request.content) if request.content else None
        return data_response(answer)

    return handler


def _unreached(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"no request is sent, got {request.method} {request.url}")


def _table(output: str) -> dict[str, str]:
    """The field/value table as a mapping."""
    _header, _separator, *rows = output.splitlines()
    return {field: value.strip() for field, _, value in (row.partition(" ") for row in rows)}


@pytest.mark.parametrize(("verb", "method"), [("get", "GET"), ("remove", "DELETE")])
def test_get_and_remove_print_the_vendor_app(monkeypatch: pytest.MonkeyPatch, verb: str, method: str) -> None:
    seen: dict[str, Any] = {}
    result = run_cli(monkeypatch, _capture(seen, _VIEW), [*_GROUP, verb, "team_tools", "remote"])
    assert result.exit_code == 0, result.output
    assert seen == {"request": (method, _ROUTE), "body": None}
    assert _table(result.output) == {
        "client_id": "app",
        "token_endpoint_auth_method": "client_secret_basic",
        "issuer": "https://auth.example.com",
        "secret_set": "true",
    }


def test_each_path_value_is_one_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    result = run_cli(monkeypatch, _capture(seen, _VIEW), [*_GROUP, "get", "acme/team tools", "a/b"])
    assert result.exit_code == 0, result.output
    assert seen["request"] == ("GET", "/api/marketplace/items/acme%2Fteam%20tools/connectors/a%2Fb/vendor-app")


def test_set_reads_the_secret_from_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    options = ["--client-id", "app", "--client-secret-file", "-"]
    options += ["--auth-method", "client_secret_basic", "--issuer", "https://auth.example.com"]
    result = run_cli(
        monkeypatch,
        _capture(seen, _VIEW),
        [*_GROUP, "set", "team_tools", "remote", *options],
        stdin=f"{_SECRET}\n",
    )
    assert result.exit_code == 0, result.output
    assert seen == {
        "request": ("PUT", _ROUTE),
        "body": {
            "client_id": "app",
            "client_secret": _SECRET,
            "token_endpoint_auth_method": "client_secret_basic",
            "issuer": "https://auth.example.com",
        },
    }
    assert _table(result.output)["secret_set"] == "true"
    assert _SECRET not in result.output


def test_set_reads_the_secret_from_a_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    secret_file = tmp_path / "secret"
    secret_file.write_text(f"{_SECRET}\n")
    seen: dict[str, Any] = {}
    result = run_cli(
        monkeypatch,
        _capture(seen, _VIEW),
        [*_GROUP, "set", "team_tools", "remote", "--client-id", "app", "--client-secret-file", str(secret_file)],
    )
    assert result.exit_code == 0, result.output
    assert seen["body"] == {"client_id": "app", "client_secret": _SECRET}


def test_set_without_a_secret_sends_the_client_id_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    result = run_cli(monkeypatch, _capture(seen, _VIEW), [*_GROUP, "set", "team_tools", "remote", "--client-id", "app"])
    assert result.exit_code == 0, result.output
    assert seen["body"] == {"client_id": "app"}


def test_set_refuses_the_secret_as_an_argument(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(
        monkeypatch,
        _unreached,
        [*_GROUP, "set", "team_tools", "remote", "--client-id", "app", "--client-secret", _SECRET],
    )
    assert result.exit_code == 2
    assert "No such option" in visible(result.output)


def test_set_refuses_an_empty_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(
        monkeypatch,
        _unreached,
        [*_GROUP, "set", "team_tools", "remote", "--client-id", "app", "--client-secret-file", "-"],
        stdin="\n",
    )
    assert result.exit_code == 2
    assert "--client-secret-file: the client secret is empty" in visible(result.output)


@pytest.mark.parametrize("redirect_uri", ["https://tai.example.com/callback", None])
def test_discover_prints_how_the_connector_signs_in(monkeypatch: pytest.MonkeyPatch, redirect_uri: str | None) -> None:
    seen: dict[str, Any] = {}
    answer = {**_DISCOVERY, "redirect_uri": redirect_uri}
    result = run_cli(monkeypatch, _capture(seen, answer), [*_GROUP, "discover", "team_tools", "remote"])
    assert result.exit_code == 0, result.output
    assert seen == {"request": ("GET", f"{_ROUTE}/discovery"), "body": None}
    assert _table(result.output) == {
        "authorization_servers": '["https://auth.example.com"]',
        "redirect_uri": redirect_uri or "",
        "client_set": "false",
    }


def test_json_prints_the_answer_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = {**_DISCOVERY, "redirect_uri": None}
    result = run_cli(monkeypatch, _capture({}, answer), [*_GROUP, "discover", "team_tools", "remote"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == answer


_REFUSAL = "connector remote of team_tools has no vendor app"


@pytest.mark.parametrize("args", [["get"], ["set", "--client-id", "app"], ["remove"], ["discover"]])
def test_a_refusal_prints_the_server_s_text(monkeypatch: pytest.MonkeyPatch, args: list[str]) -> None:
    verb, *options = args
    result = run_cli(
        monkeypatch,
        lambda _request: error_response(_REFUSAL, 404),
        [*_GROUP, verb, "team_tools", "remote", *options],
    )
    assert result.exit_code == 1
    assert _REFUSAL in visible(result.output)


@pytest.mark.parametrize(
    ("verb", "text"),
    [
        ("get", "Show the vendor app registered for an installed item's connector."),
        ("set", "Register the vendor app an installed item's connector signs in with: its client id and secret."),
        ("remove", "Remove the vendor app registered for an installed item's connector."),
        (
            "discover",
            "Show how an installed item's connector signs in: its authorization servers, the redirect URI to "
            "register, whether a vendor app is set.",
        ),
    ],
)
def test_help_names_the_act(monkeypatch: pytest.MonkeyPatch, verb: str, text: str) -> None:
    result = run_cli(monkeypatch, _unreached, [*_GROUP, verb, "--help"])
    assert result.exit_code == 0, result.output
    assert text in visible(result.output)
