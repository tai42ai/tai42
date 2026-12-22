"""``tai connections`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from .remote_harness import data_response, error_response, run_cli, table_cell, visible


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
        ["connections", "sub-services", "c1", "--enable", "mail"],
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


_FLOWS = pytest.mark.parametrize(
    "argv",
    [["connections", "connect", "acme"], ["connections", "reconnect", "c1"]],
    ids=["connect", "reconnect"],
)

_UNANSWERED = pytest.mark.parametrize(
    ("outcome", "line"),
    [
        (
            {"ask_held": "bind the account first"},
            "Connected. Your session's question is still open: bind the account first.",
        ),
        (
            {"ask_closed": "the session ended"},
            "Connected. The question this answered is no longer open: the session ended.",
        ),
    ],
    ids=["held", "closed"],
)


@_FLOWS
def test_a_way_given_is_sent_and_one_omitted_is_not(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> None:
    seen: dict = {}
    handler = _capture(seen, {"connection_id": "c1"})
    assert run_cli(monkeypatch, handler, argv).exit_code == 0
    assert "way" not in seen["body"]
    assert run_cli(monkeypatch, handler, [*argv, "--way", "token"]).exit_code == 0
    assert seen["body"]["way"] == "token"


@_FLOWS
def test_a_field_value_goes_as_typed_split_at_the_first_equals_sign(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    seen: dict = {}
    handler = _capture(seen, {"connection_id": "c1"})
    result = run_cli(monkeypatch, handler, [*argv, "--field", "pin=1234", "--field", "key=a=b"])
    assert result.exit_code == 0, result.output
    assert seen["body"]["fields"] == {"pin": "1234", "key": "a=b"}


@_FLOWS
def test_a_field_file_sends_the_stripped_text_of_a_file_or_of_stdin_beside_the_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str]
) -> None:
    seen: dict = {}
    key = tmp_path / "key.txt"
    key.write_text("from-file\n")
    result = run_cli(
        monkeypatch,
        _capture(seen, {"connection_id": "c1"}),
        [*argv, "--field", "region=eu", "--field-file", f"api_key={key}", "--field-file", "api_secret=-"],
        stdin="from-stdin\n",
    )
    assert result.exit_code == 0, result.output
    assert seen["body"]["fields"] == {"region": "eu", "api_key": "from-file", "api_secret": "from-stdin"}


@_FLOWS
@pytest.mark.parametrize(
    ("options", "refusal"),
    [
        (["--field-file", "a=-", "--field-file", "b=-"], "only one option may read from stdin"),
        (["--field", "a=1", "--field", "a=2"], "key 'a' was given more than once (via --field)"),
        (["--field-file", "a=-", "--field-file", "a=x"], "key 'a' was given more than once (via --field-file)"),
        (["--field", "a=1", "--field-file", "a=-"], "key 'a' was given more than once (via --field-file)"),
        (["--field-file", "a"], "expected KEY=PATH, got 'a'"),
        (["--field", "a"], "expected KEY=VALUE, got 'a'"),
        (["--field-file", "a=missing/file"], "cannot read 'missing/file'"),
    ],
)
def test_fields_no_one_source_settles_are_a_usage_error_before_any_request(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], options: list[str], refusal: str
) -> None:
    seen: dict = {}
    result = run_cli(monkeypatch, _capture(seen, {}), [*argv, *options], stdin="text")
    assert result.exit_code == 2, result.output
    assert refusal in visible(result.output)
    assert seen == {}


@_FLOWS
def test_a_sign_in_prints_its_authorize_url_alone(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> None:
    answer = {"flow_id": "f1", "authorize_url": "https://vendor.example/auth?a=1\x1b&b=2"}
    result = run_cli(monkeypatch, _capture({}, answer), argv)
    assert result.exit_code == 0, result.output
    assert result.stdout == "https://vendor.example/auth?a=1&b=2\n"
    assert result.stderr == ""
    as_json = run_cli(monkeypatch, _capture({}, answer), argv, json_output=True)
    assert json.loads(as_json.stdout) == answer


@_FLOWS
def test_a_form_s_connection_prints_as_a_record(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> None:
    result = run_cli(monkeypatch, _capture({}, {"connection_id": "c1", "way": "token"}), argv)
    assert result.exit_code == 0, result.output
    assert [line.split() for line in result.stdout.splitlines()[2:]] == [["connection_id", "c1"], ["way", "token"]]
    assert result.stderr == ""


@_FLOWS
@_UNANSWERED
def test_an_unanswered_ask_prints_the_connection_then_its_line_on_stderr_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], outcome: dict[str, str], line: str
) -> None:
    requests: list[str] = []
    answer = {"connection_id": "c1", "way": "token", **outcome}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.method)
        return data_response(answer)

    given = [*argv, "--field", "api_key=k1", "--for-ask", "a1"]
    result = run_cli(monkeypatch, handler, given)
    assert (result.exit_code, result.stderr) == (1, f"{line}\n")
    ((name, text),) = outcome.items()
    assert [*result.stdout.splitlines()[-1].split(maxsplit=1)] == [name, text]
    assert requests == ["POST"]
    as_json = run_cli(monkeypatch, handler, given, json_output=True)
    assert (as_json.exit_code, as_json.stderr) == (1, f"{line}\n")
    assert json.loads(as_json.stdout) == answer


@_FLOWS
@pytest.mark.parametrize("outcome", ["ask_held", "ask_closed"])
def test_an_unanswered_asks_text_keeps_its_line_breaks_and_tabs_on_stderr(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], outcome: str
) -> None:
    answer = {"connection_id": "c1", outcome: "line one\n\tline two\x1b"}
    result = run_cli(monkeypatch, lambda r: data_response(answer), [*argv, "--for-ask", "a1"])
    assert result.exit_code == 1
    assert result.stderr.endswith(": line one\n\tline two.\n")


def test_sub_services_puts_the_enabled_set(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    handler = _capture(seen, {"connection_id": "c1", "enabled_sub_services": ["files", "mail"]})
    result = run_cli(
        monkeypatch, handler, ["connections", "sub-services", "c1", "--enable", "mail", "--enable", "files"]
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


def test_connectors_lists_each_connector_with_its_ways_in_one_cell(monkeypatch: pytest.MonkeyPatch) -> None:
    ways = [
        {"id": "signin", "label": "Sign in", "kind": "oauth", "fields": []},
        {"id": "token", "label": "API key", "kind": "form", "fields": [{"name": "api_key", "secret": True}]},
    ]
    listing = {
        "connectors": [
            {
                "id": "acme",
                "item": "acme",
                "display_name": "Acme",
                "category": "email",
                "cardinality": "one",
                "ways": ways,
                "sub_services": [],
            }
        ],
        "categories": [{"id": "email", "display_name": "Email", "sort_order": 1}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/connections/connectors"
        return data_response(listing)

    result = run_cli(monkeypatch, handler, ["connections", "connectors"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0].split() == ["id", "cardinality", "ways"]
    assert table_cell(result.output, "id") == "acme"
    assert table_cell(result.output, "cardinality") == "one"
    assert json.loads(table_cell(result.output, "ways")) == ways
    as_json = run_cli(monkeypatch, handler, ["connections", "connectors"], json_output=True)
    assert json.loads(as_json.output) == listing


def test_list_shows_each_connection_with_its_way_and_the_scopes_it_needs(monkeypatch: pytest.MonkeyPatch) -> None:
    listing = {
        "items": [
            {
                "connection_id": "c1",
                "connector_id": "acme",
                "way": "signin",
                "kind": "oauth",
                "owner": "alice",
                "visibility": "private",
                "account_identity": "alice@acme.example",
                "state": "active",
                "state_text": "stated",
                "vendor_revocation": None,
                "scopes_wanted": ["files.read", "files.write"],
            },
            {"connection_id": "c2", "connector_id": "acme", "way": "token", "scopes_wanted": []},
        ],
        "total": 2,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/connections"
        return data_response(listing)

    result = run_cli(monkeypatch, handler, ["connections", "list"])
    assert result.exit_code == 0, result.output
    shown = {
        "connection_id": "c1",
        "connector_id": "acme",
        "way": "signin",
        "account_identity": "alice@acme.example",
        "state": "active",
        "scopes_wanted": "needs: files.read, files.write",
        "visibility": "private",
        "owner": "alice",
        "vendor_revocation": "",
    }
    assert result.output.splitlines()[0].split() == list(shown)
    assert {column: table_cell(result.output, column) for column in shown} == shown
    assert result.output.count("needs:") == 1
    as_json = run_cli(monkeypatch, handler, ["connections", "list"], json_output=True)
    assert json.loads(as_json.output) == listing


@pytest.mark.parametrize(
    ("verb", "sentence"),
    [
        ("connectors", "List the services that carry a connector."),
        ("list", "List your connections and the shared ones."),
        ("get", "Show a connection."),
        ("connect", "Connect a service: sign in to it, or give its form fields."),
        ("reconnect", "Reconnect a connection whose sign-in expired or was revoked, or re-make it another way."),
        ("disconnect", "Disconnect a connection."),
        ("sub-services", "Choose which of a service's sub-services a connection enables."),
        ("share", "Make a connection the deployment's shared one."),
        ("unshare", "Stop sharing a connection."),
        ("reencrypt-tokens", "Re-encrypt every stored token under the current key."),
    ],
)
def test_each_verb_s_help_opens_with_its_sentence(monkeypatch: pytest.MonkeyPatch, verb: str, sentence: str) -> None:
    result = run_cli(monkeypatch, _capture({}, {}), ["connections", verb, "--help"])
    assert result.exit_code == 0, result.output
    assert sentence in visible(result.output)
