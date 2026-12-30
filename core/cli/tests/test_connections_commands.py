"""``tai connections`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from .remote_harness import data_response, error_response, run_cli, table_cell, visible


def _connector(connector_id: str = "acme", *, connect: str | None = None) -> dict[str, Any]:
    return {"id": connector_id, "display_name": "Acme", "lines": {"about": None, "connect": connect}}


def _read(request: httpx.Request, connector: dict[str, Any] | None = None) -> httpx.Response | None:
    """What a flow reads before it posts: the connector, and the connection ``c1`` of it."""
    connector = connector or _connector()
    if request.method != "GET":
        return None
    if request.url.path.startswith("/api/connectors/"):
        return data_response(connector)
    if request.url.path == "/api/connections":
        return data_response({"items": [{"connection_id": "c1", "connector_id": connector["id"]}]})
    return None


def _capture(seen: dict[str, Any], answer: dict[str, Any], connector: dict[str, Any] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if (read := _read(request, connector)) is not None:
            return read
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


def test_connect_takes_a_connector_s_name_for_its_id(monkeypatch: pytest.MonkeyPatch) -> None:
    posted: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert request.url.path == "/api/connectors/notes"
            return data_response({"id": "notes_0a1b2c3d", "display_name": "Notes"})
        posted.append(json.loads(request.content))
        return data_response({"connection_id": "c1"})

    result = run_cli(monkeypatch, handler, ["connections", "connect", "notes", "--way", "token"])
    assert result.exit_code == 0, result.output
    assert posted == [{"connector_id": "notes_0a1b2c3d", "way": "token", "fields": {}}]


def test_a_refused_connect_prints_the_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("you already have a connection of acme", 409)

    result = run_cli(monkeypatch, handler, ["connections", "connect", "acme", "--way", "token"])
    assert result.exit_code != 0
    assert "you already have a connection of acme" in result.output


def test_a_connect_that_names_no_way_is_a_usage_error_before_any_request(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    result = run_cli(monkeypatch, _capture(seen, {}), ["connections", "connect", "acme"])
    assert result.exit_code == 2, result.output
    assert "Missing option '--way'" in visible(result.output)
    assert seen == {}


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
        ["connections", "connect", "acme", "--way", "token"],
        ["connections", "reconnect", "c1"],
        ["connections", "sub-services", "c1", "--enable", "mail"],
    ],
)
def test_a_given_return_url_is_sent(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> None:
    seen: dict = {}
    result = run_cli(monkeypatch, _capture(seen, {"flow_id": "f1"}), [*argv, "--return-url", "/back"])
    assert result.exit_code == 0, result.output
    assert seen["body"]["return_url"] == "/back"


@pytest.mark.parametrize(
    "argv", [["connections", "connect", "acme", "--way", "token"], ["connections", "reconnect", "c1"]]
)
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
    [
        ["connections", "connect", "acme", "--way", "token"],
        ["connections", "reconnect", "c1"],
    ],
    ids=["connect", "reconnect"],
)

_SANDBOX_LINE = "This server is Alice's MCP server. It runs in your sandbox."


@_FLOWS
@pytest.mark.parametrize(
    ("options", "answer", "sent"), [([], "y\n", True), ([], "n\n", False), (["--yes"], None, True)]
)
def test_a_connector_run_in_a_sandbox_is_told_of_and_asked_about_first(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], options: list[str], answer: str | None, sent: bool
) -> None:
    seen: dict = {}
    handler = _capture(seen, {"flow_id": "f1", "authorize_url": "https://x"}, _connector(connect=_SANDBOX_LINE))
    result = run_cli(monkeypatch, handler, [*argv, *options], stdin=answer)
    assert result.exit_code == (0 if sent else 1), result.output
    assert result.stderr.startswith(f"{_SANDBOX_LINE}\n")
    assert ("Connect Acme?" in result.stderr) == (not options)
    assert ("body" in seen) == sent
    assert result.stdout.strip() == ("https://x" if sent else "")


def test_a_reconnect_of_a_connection_not_listed_is_the_server_s_to_refuse(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _read(request) or error_response("connection not found", 404)

    result = run_cli(monkeypatch, handler, ["connections", "reconnect", "missing"])
    assert result.exit_code == 1
    assert "connection not found" in result.output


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


def test_a_reconnect_that_names_no_way_sends_none(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    assert (
        run_cli(monkeypatch, _capture(seen, {"connection_id": "c1"}), ["connections", "reconnect", "c1"]).exit_code == 0
    )
    assert "way" not in seen["body"]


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
        return _read(request) or data_response(answer)

    given = [*argv, "--field", "api_key=k1", "--for-ask", "a1"]
    result = run_cli(monkeypatch, handler, given)
    assert (result.exit_code, result.stderr) == (1, f"{line}\n")
    ((name, text),) = outcome.items()
    assert [*result.stdout.splitlines()[-1].split(maxsplit=1)] == [name, text]
    assert requests.count("POST") == 1
    as_json = run_cli(monkeypatch, handler, given, json_output=True)
    assert (as_json.exit_code, as_json.stderr) == (1, f"{line}\n")
    assert json.loads(as_json.stdout) == answer


@pytest.mark.parametrize(
    "argv",
    [
        ["connections", "connect", "acme", "--way", "token", "--for-ask", "a1"],
        ["connections", "reconnect", "c1", "--for-ask", "a1"],
        ["connections", "confirm-ask", "c1", "a1"],
    ],
    ids=["connect", "reconnect", "confirm-ask"],
)
def test_a_question_left_for_the_person_prints_its_text_and_the_command_that_says_yes(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    answer = {"connection_id": "c1", "ask": "a1", "ask_confirm": "Give the session this account?"}
    result = run_cli(monkeypatch, _capture({}, answer), argv)
    assert (result.exit_code, result.stderr) == (
        1,
        "Give the session this account?\nrun tai connections confirm-ask c1 a1 to answer yes\n",
    )
    assert result.stdout.splitlines()[2].split() == ["connection_id", "c1"]


def test_confirm_ask_sends_the_ask_and_prints_the_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    handler = _capture(seen, {"connection_id": "c1", "ask": "a1"})
    result = run_cli(monkeypatch, handler, ["connections", "confirm-ask", "c1", "a1"])
    assert (result.exit_code, result.stderr) == (0, "")
    assert (seen["method"], seen["path"]) == ("POST", "/api/connections/c1/confirm-ask")
    assert seen["body"] == {"ask": "a1"}
    assert [line.split() for line in result.stdout.splitlines()[2:]] == [["connection_id", "c1"], ["ask", "a1"]]


@_FLOWS
@pytest.mark.parametrize("outcome", ["ask_held", "ask_closed"])
def test_an_unanswered_asks_text_keeps_its_line_breaks_and_tabs_on_stderr(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], outcome: str
) -> None:
    answer = {"connection_id": "c1", outcome: "line one\n\tline two\x1b"}
    result = run_cli(monkeypatch, _capture({}, answer), [*argv, "--for-ask", "a1"])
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
    ("options", "sent"),
    [
        ([], {}),
        (["--set", "max_items=5", "--set", "label=north"], {"max_items": 5, "label": "north"}),
        (["--settings", '{"group": {"names": []}, "max_items": 1}'], {"group": {"names": []}, "max_items": 1}),
        (["--settings", '{"max_items": 1}', "--set", "max_items=5"], {"max_items": 5}),
    ],
    ids=["none", "pairs", "object", "a-pair-over-the-object"],
)
def test_settings_puts_what_is_given_as_the_whole(
    monkeypatch: pytest.MonkeyPatch, options: list[str], sent: dict[str, Any]
) -> None:
    seen: dict = {}
    handler = _capture(seen, {"connection_id": "c1", "settings": sent})
    result = run_cli(monkeypatch, handler, ["--json", "connections", "settings", "c1", *options])
    assert result.exit_code == 0, result.output
    assert (seen["method"], seen["path"]) == ("PUT", "/api/connections/c1/settings")
    assert seen["body"] == {"settings": sent}
    assert json.loads(result.output) == {"connection_id": "c1", "settings": sent}


def test_settings_are_read_from_a_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source = tmp_path / "own.json"
    source.write_text('{"group": {"max_items": 5}}')
    seen: dict = {}
    argv = ["connections", "settings", "c1", "--settings-file", str(source)]
    result = run_cli(monkeypatch, _capture(seen, {"connection_id": "c1", "settings": {}}), argv)
    assert result.exit_code == 0, result.output
    assert seen["body"] == {"settings": {"group": {"max_items": 5}}}


@pytest.mark.parametrize(
    ("argv", "method", "path", "body"),
    [
        (["connections", "get", "c1"], "GET", "/api/connections/c1", None),
        (["connections", "disconnect", "c1"], "DELETE", "/api/connections/c1", None),
        (["connections", "list-tools", "c1"], "POST", "/api/connections/c1/list-tools", None),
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
                "unavailable": "connector acme is not yours or does not exist",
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
        "unavailable": "connector acme is not yours or does not exist",
    }
    assert result.output.splitlines()[0].split() == list(shown)
    assert {column: table_cell(result.output, column) for column in shown} == shown
    assert result.output.count("needs:") == 1
    as_json = run_cli(monkeypatch, handler, ["connections", "list"], json_output=True)
    assert json.loads(as_json.output) == listing


@pytest.mark.parametrize(
    ("verb", "sentence"),
    [
        ("list", "List your connections and the shared ones."),
        ("get", "Show a connection."),
        ("connect", "Connect a service: sign in to it, or give its form fields."),
        ("reconnect", "Reconnect a connection whose sign-in expired or was revoked, or re-make it another way."),
        ("disconnect", "Disconnect a connection."),
        ("sub-services", "Choose which of a service's sub-services a connection enables."),
        ("settings", "Set a connection's own settings; one not given uses the installation's value."),
        ("confirm-ask", "Say yes to a session's question over a connection already made."),
        ("list-tools", "List a connection's tools again, as its servers offer them now."),
        ("unshare", "Stop sharing a connection."),
        ("reencrypt-tokens", "Re-encrypt every stored token under the current key."),
    ],
)
def test_each_verb_s_help_opens_with_its_sentence(monkeypatch: pytest.MonkeyPatch, verb: str, sentence: str) -> None:
    result = run_cli(monkeypatch, _capture({}, {}), ["connections", verb, "--help"])
    assert result.exit_code == 0, result.output
    assert sentence in visible(result.output)


def test_reencrypt_tokens_prints_every_count(monkeypatch: pytest.MonkeyPatch) -> None:
    counts = {
        "scanned": 3,
        "reencrypted": 2,
        "skipped": 1,
        "failed": 0,
        "failed_connection_ids": [],
        "clients_scanned": 2,
        "clients_reencrypted": 2,
        "clients_skipped": 0,
        "clients_failed": 0,
        "failed_client_row_ids": [],
        "variables_scanned": 4,
        "variables_reencrypted": 1,
        "variables_skipped": 2,
        "variables_failed": 1,
        "failed_variable_names": ["API_TOKEN"],
        "cas_retries": 0,
    }
    result = run_cli(monkeypatch, _capture({}, counts), ["connections", "reencrypt-tokens"])
    assert result.exit_code == 0, result.output
    for name in counts:
        assert name in result.output
    assert "API_TOKEN" in result.output
