"""``tai connections`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from .remote_harness import data_response, error_response, run_cli


def _capture(seen: dict[str, Any], answer: dict[str, Any]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content) if request.content else None
        return data_response(answer)

    return handler


def test_connect_sends_the_connector_the_way_and_its_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    handler = _capture(seen, {"connection_id": "c1"})
    result = run_cli(
        monkeypatch, handler, ["connections", "connect", "acme", "--way", "token", "--field", "api_key=k1"]
    )
    assert result.exit_code == 0, result.output
    assert (seen["method"], seen["path"]) == ("POST", "/api/connections/start")
    # No --return-url: the server lands the flow on the deployment's declared page.
    assert seen["body"] == {"connector_id": "acme", "way": "token", "fields": {"api_key": "k1"}}


def test_connect_without_a_way_sends_none(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    result = run_cli(
        monkeypatch, _capture(seen, {"flow_id": "f1", "authorize_url": "https://x"}), ["connections", "connect", "acme"]
    )
    assert result.exit_code == 0, result.output
    assert seen["body"] == {"connector_id": "acme", "fields": {}}


def test_a_refused_connect_prints_the_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("you already have a connection of acme", 409)

    result = run_cli(monkeypatch, handler, ["connections", "connect", "acme"])
    assert result.exit_code != 0
    assert "you already have a connection of acme" in result.output


def test_reconnect_sends_another_way_and_its_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    handler = _capture(seen, {"flow_id": "f1", "authorize_url": "https://x"})
    result = run_cli(monkeypatch, handler, ["connections", "reconnect", "c1", "--way", "signin"])
    assert result.exit_code == 0, result.output
    assert (seen["method"], seen["path"]) == ("POST", "/api/connections/c1/reconnect")
    assert seen["body"] == {"way": "signin", "fields": {}}


@pytest.mark.parametrize(
    "argv",
    [
        ["connections", "connect", "acme"],
        ["connections", "reconnect", "c1"],
        ["connections", "sub-services", "c1", "--sub-service", "mail"],
    ],
)
def test_a_given_return_url_is_sent(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> None:
    seen: dict = {}
    result = run_cli(monkeypatch, _capture(seen, {"flow_id": "f1"}), [*argv, "--return-url", "/back"])
    assert result.exit_code == 0, result.output
    assert seen["body"]["return_url"] == "/back"


@pytest.mark.parametrize("argv", [["connections", "connect", "acme"], ["connections", "reconnect", "c1"]])
def test_for_ask_names_the_ask_in_the_flow_s_body_beside_the_return_url(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    seen: dict = {}
    result = run_cli(
        monkeypatch, _capture(seen, {"flow_id": "f1"}), [*argv, "--for-ask", "a1", "--return-url", "/back"]
    )
    assert result.exit_code == 0, result.output
    assert (seen["body"]["ask"], seen["body"]["return_url"]) == ("a1", "/back")


def test_a_held_ask_is_printed_with_the_connection_and_nothing_else_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[str] = []
    answer = {"connection_id": "c1", "way": "token", "ask_held": "bind the account to the session first"}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(f"{request.method} {request.url.path}")
        return data_response(answer)

    argv = ["connections", "connect", "acme", "--field", "api_key=k1", "--for-ask", "a1"]
    result = run_cli(monkeypatch, handler, argv)
    assert result.exit_code == 0, result.output
    assert "bind the account to the session first" in result.output
    assert requests == ["POST /api/connections/start"]


def test_sub_services_puts_the_enabled_set(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    handler = _capture(seen, {"connection_id": "c1", "enabled_sub_services": ["files", "mail"]})
    result = run_cli(
        monkeypatch, handler, ["connections", "sub-services", "c1", "--sub-service", "mail", "--sub-service", "files"]
    )
    assert result.exit_code == 0, result.output
    assert (seen["method"], seen["path"]) == ("PUT", "/api/connections/c1/sub-services")
    assert seen["body"] == {"enabled_sub_services": ["mail", "files"]}


@pytest.mark.parametrize(
    ("argv", "method", "path", "body"),
    [
        (["connections", "get", "c1"], "GET", "/api/connections/c1", None),
        (["connections", "disconnect", "c1"], "DELETE", "/api/connections/c1", None),
        (["connections", "share", "c1"], "POST", "/api/connections/c1/share", {"with": "*"}),
        (["connections", "unshare", "c1"], "POST", "/api/connections/c1/unshare", None),
        (["connections", "reencrypt-tokens"], "POST", "/api/connections/tokens/reencrypt", None),
    ],
)
def test_each_verb_calls_its_route(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], method: str, path: str, body: dict | None
) -> None:
    seen: dict = {}
    result = run_cli(monkeypatch, _capture(seen, {"connection_id": "c1"}), argv)
    assert result.exit_code == 0, result.output
    assert (seen["method"], seen["path"], seen["body"]) == (method, path, body)


def test_get_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("connection not found", 404)

    result = run_cli(monkeypatch, handler, ["connections", "get", "missing"])
    assert result.exit_code != 0
    assert "connection not found" in result.output


def test_connectors_lists_each_connector_with_its_cardinality(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/connections/connectors"
        return data_response(
            {
                "connectors": [
                    {"id": "acme", "item": "acme", "display_name": "Acme", "category": "email", "cardinality": "one"}
                ],
                "categories": [{"id": "email", "display_name": "Email", "sort_order": 1}],
            }
        )

    result = run_cli(monkeypatch, handler, ["connections", "connectors"])
    assert result.exit_code == 0, result.output
    assert "acme" in result.output
    assert "one" in result.output


def test_list_shows_each_connection_with_its_way_and_the_scopes_it_needs(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/connections"
        return data_response(
            {
                "items": [
                    {"connection_id": "c1", "connector_id": "acme", "way": "signin", "scopes_wanted": ["files.write"]},
                    {"connection_id": "c2", "connector_id": "acme", "way": "token", "scopes_wanted": []},
                ],
                "total": 2,
            }
        )

    result = run_cli(monkeypatch, handler, ["connections", "list"])
    assert result.exit_code == 0, result.output
    assert "signin" in result.output
    assert "needs: files.write" in result.output
    assert result.output.count("needs:") == 1
    as_json = run_cli(monkeypatch, handler, ["connections", "list"], json_output=True)
    assert json.loads(as_json.output)["items"][0]["scopes_wanted"] == ["files.write"]
