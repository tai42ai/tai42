"""``tai scopes`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json

import httpx
import pytest

from .remote_harness import data_response, error_response, run_cli, visible


def test_scopes_routes_renders_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/auth/routes"
        return data_response([{"path": "/api/tools", "methods": ["GET"], "mapped": None}])

    result = run_cli(monkeypatch, handler, ["scopes", "routes"])
    assert result.exit_code == 0, result.output
    assert "/api/tools" in result.output


def test_scopes_public_list(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/auth/public-routes"
        return data_response(["/metrics"])

    result = run_cli(monkeypatch, handler, ["scopes", "public-list"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == ["/metrics"]


def test_scopes_public_list_prints_one_row_per_url(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, lambda _: data_response(["/metrics", "/open"]), ["scopes", "public-list"])
    assert result.exit_code == 0, result.output
    assert [line.strip() for line in result.output.splitlines()] == ["value", "--------", "/metrics", "/open"]


def test_scopes_public_pin_sends_url_and_pattern(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/auth/public-routes"
        assert json.loads(request.content) == {"url": "/open", "pattern": r"/open/\d+"}
        return data_response({"url": "/open", "emptied_scope": None, "rewritten_keys": 0})

    result = run_cli(monkeypatch, handler, ["scopes", "public-pin", "/open", "--pattern", r"/open/\d+"])
    assert result.exit_code == 0, result.output


def test_scopes_public_unpin_sends_delete_body(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/api/auth/public-routes"
        assert json.loads(request.content) == {"url": "/open"}
        return data_response({"url": "/open"})

    result = run_cli(monkeypatch, handler, ["scopes", "public-unpin", "/open"])
    assert result.exit_code == 0, result.output


def test_scopes_public_unpin_404_surfaces(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("url is not pinned public: '/open'", 404)

    result = run_cli(monkeypatch, handler, ["scopes", "public-unpin", "/open"])
    assert result.exit_code != 0
    assert "not pinned public" in result.output


def test_scopes_remove_url_sends_delete_body(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/api/auth/scopes/urls"
        assert json.loads(request.content) == {"url": "/api/tools"}
        return data_response({"url": "/api/tools", "emptied_scope": None, "rewritten_keys": 0})

    result = run_cli(monkeypatch, handler, ["scopes", "remove-url", "/api/tools"])
    assert result.exit_code == 0, result.output


def test_scopes_list_renders_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/auth/scopes"
        return data_response({"/api/tools": "read"})

    result = run_cli(monkeypatch, handler, ["scopes", "list"])
    assert result.exit_code == 0, result.output
    assert "/api/tools" in result.output


def test_scopes_add_sends_optional_pattern(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/auth/scopes"
        assert json.loads(request.content) == {"scope_id": "read", "url": "/api/tools", "pattern": "^/api/t"}
        return data_response({"scope_id": "read", "url": "/api/tools", "emptied_scope": None, "rewritten_keys": 0})

    result = run_cli(monkeypatch, handler, ["scopes", "add", "read", "/api/tools", "--pattern", "^/api/t"])
    assert result.exit_code == 0, result.output


def test_scopes_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/api/auth/scopes/read"
        return data_response({"scope_id": "read", "rewritten_keys": 1})

    result = run_cli(monkeypatch, handler, ["scopes", "delete", "read"])
    assert result.exit_code == 0, result.output


_ROUTE_WRITES = [
    pytest.param(["scopes", "add", "read", "/api/tools"], {"scope_id": "read"}, id="add"),
    pytest.param(["scopes", "remove-url", "/api/tools"], {}, id="remove-url"),
    pytest.param(["scopes", "public-pin", "/api/tools"], {}, id="public-pin"),
]


@pytest.mark.parametrize(("args", "extra"), _ROUTE_WRITES)
def test_scopes_route_write_names_the_scope_it_emptied(
    monkeypatch: pytest.MonkeyPatch, args: list[str], extra: dict[str, str]
) -> None:
    answer = {**extra, "url": "/api/tools", "emptied_scope": "old", "rewritten_keys": 2}
    result = run_cli(monkeypatch, lambda _: data_response(answer), args)
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[-1] == "Scope 'old' has no address left and was removed from 2 key(s)."


@pytest.mark.parametrize(("args", "extra"), _ROUTE_WRITES)
def test_scopes_route_write_that_empties_no_scope_prints_its_answer_alone(
    monkeypatch: pytest.MonkeyPatch, args: list[str], extra: dict[str, str]
) -> None:
    answer = {**extra, "url": "/api/tools", "emptied_scope": None, "rewritten_keys": 0}
    result = run_cli(monkeypatch, lambda _: data_response(answer), args)
    assert result.exit_code == 0, result.output
    assert "no address left" not in result.output


@pytest.mark.parametrize(("args", "extra"), _ROUTE_WRITES)
def test_scopes_route_write_under_json_prints_the_raw_answer_alone(
    monkeypatch: pytest.MonkeyPatch, args: list[str], extra: dict[str, str]
) -> None:
    answer = {**extra, "url": "/api/tools", "emptied_scope": "old", "rewritten_keys": 2}
    result = run_cli(monkeypatch, lambda _: data_response(answer), args, json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == answer


@pytest.mark.parametrize(
    ("command", "text"),
    [
        (
            "add",
            "Map a URL to a scope (optionally with a dynamic match pattern). A URL mapped again leaves its old scope "
            "and keeps no pattern it had unless ``--pattern`` gives one; "
            "a scope left with no URL is removed from every key that holds it.",
        ),
        (
            "remove-url",
            "Remove a URL from every scope that references it. "
            "A scope left with no URL is removed from every key that holds it.",
        ),
        ("delete", "Delete a scope: its URLs are unmapped and the scope is removed from every key that holds it."),
        (
            "public-pin",
            "A URL pinned public leaves its scope and keeps no pattern it had unless ``--pattern`` gives one; "
            "a scope left with no URL is removed from every key that holds it.",
        ),
    ],
)
def test_scopes_help_says_what_the_write_does_to_keys(monkeypatch: pytest.MonkeyPatch, command: str, text: str) -> None:
    result = run_cli(monkeypatch, lambda _: data_response({}), ["scopes", command, "--help"])
    assert result.exit_code == 0, result.output
    assert text in visible(result.output)


def test_scopes_add_prints_the_refused_pattern(monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = "pattern '(' does not compile: missing ), unterminated subpattern at position 0"
    result = run_cli(
        monkeypatch,
        lambda _: error_response(refusal, 400),
        ["scopes", "add", "read", "/api/tools", "--pattern", "("],
    )
    assert result.exit_code != 0
    assert refusal in visible(result.output)
