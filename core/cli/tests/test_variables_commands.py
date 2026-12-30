"""``tai variables`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from .remote_harness import data_response, error_response, field_table, run_cli, table_cell, visible

_PLAIN = {
    "name": "REPORT_REGION",
    "value": "north",
    "secret": False,
    "has_value": True,
    "owner": "p-alice",
    "owner_display_name": "Alice",
    "visibility": "private",
    "shared_with": None,
    "enabled": True,
    "transferred_by": None,
    "transferred_at": None,
    "created_at": "2026-01-01T00:00:00Z",
    "updated_at": "2026-01-01T00:00:00Z",
}
_SECRET = {**_PLAIN, "name": "REPORT_TOKEN", "value": None, "secret": True}
_EMPTIED = {**_SECRET, "has_value": False}

_TEXT = "first\r\n  second\n\n"


class _Store:
    """The value routes over the variables ``held`` by the caller and the names ``taken`` by others."""

    def __init__(self, *, held: tuple[str, ...] = (), taken: tuple[str, ...] = ()) -> None:
        self.held = held
        self.taken = taken
        self.requests: list[tuple[str, str, dict[str, object]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append((request.method, request.url.path, body))
        name = body["name"] if request.method == "POST" else request.url.path.rsplit("/", 1)[1]
        if request.method == "PUT" and name not in self.held:
            return error_response(f"variable {name} is not yours or does not exist", 404)
        if request.method == "POST" and name in (*self.held, *self.taken):
            return error_response(f"variable {name} already exists", 409)
        return data_response({**_PLAIN, "name": name})


def test_variables_share_prints_who_the_variable_is_shared_with(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = {"name": "REPORT_TOKEN", "visibility": "shared", "shared_with": ["alice"]}

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("POST", "/api/variables/REPORT_TOKEN/share")
        return data_response(answer)

    result = run_cli(monkeypatch, handler, ["--json", "variables", "share", "REPORT_TOKEN", "--with", "alice"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == answer


@pytest.mark.parametrize("verb", [["share", "--with", "alice"], ["unshare"]])
def test_a_refused_share_or_unshare_fails_with_the_servers_words(
    monkeypatch: pytest.MonkeyPatch, verb: list[str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("variable REPORT_TOKEN is not yours or does not exist", 404)

    result = run_cli(monkeypatch, handler, ["variables", verb[0], "REPORT_TOKEN", *verb[1:]])
    assert result.exit_code == 1
    assert "variable REPORT_TOKEN is not yours or does not exist" in result.output


def test_list_prints_one_row_per_variable_with_whether_it_has_a_value(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", "/api/variables")
        return data_response({"items": [_EMPTIED, _PLAIN]})

    result = run_cli(monkeypatch, handler, ["variables", "list"])
    assert result.exit_code == 0, result.output
    assert len(result.output.splitlines()) == 4
    assert table_cell(result.output, "name") == "REPORT_TOKEN"
    assert table_cell(result.output, "value") == ""
    assert table_cell(result.output, "has_value") == "false"
    assert table_cell(result.output, "owner_display_name") == "Alice"


@pytest.mark.parametrize(
    ("view", "printed"),
    [
        (_PLAIN, {"value": "north", "secret": "false"}),
        (_SECRET, {"secret": "true"}),
        (_EMPTIED, {"value": "has no value", "secret": "true"}),
    ],
    ids=["plain", "secret", "emptied"],
)
def test_get_prints_the_value_of_a_plain_variable_alone(
    monkeypatch: pytest.MonkeyPatch, view: dict[str, object], printed: dict[str, str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", f"/api/variables/{view['name']}")
        return data_response(view)

    result = run_cli(monkeypatch, handler, ["variables", "get", str(view["name"])])
    assert result.exit_code == 0, result.output
    fields = field_table(result.output)
    assert fields["name"] == view["name"]
    assert {field: fields[field] for field in ("value", "secret") if field in fields} == printed


def test_get_under_json_prints_the_answer_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(
        monkeypatch, lambda _request: data_response(_EMPTIED), ["variables", "get", "REPORT_TOKEN"], json_output=True
    )
    assert json.loads(result.output) == _EMPTIED


def test_set_replaces_the_value_of_a_variable_you_own(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store(held=("REPORT_REGION",))
    result = run_cli(monkeypatch, store, ["variables", "set", "REPORT_REGION", "--value", "south"])
    assert (result.exit_code, result.output) == (0, "Replaced REPORT_REGION\n")
    assert store.requests == [("PUT", "/api/variables/REPORT_REGION", {"value": "south"})]


def test_set_creates_the_variable_where_you_own_none_of_the_name(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store()
    result = run_cli(monkeypatch, store, ["variables", "set", "REPORT_REGION", "--value", "south"])
    assert (result.exit_code, result.output) == (0, "Created REPORT_REGION\n")
    created = {"name": "REPORT_REGION", "value": "south", "secret": False}
    assert store.requests[-1] == ("POST", "/api/variables", created)


def test_set_secret_creates_a_secret_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store()
    result = run_cli(monkeypatch, store, ["variables", "set", "REPORT_TOKEN", "--secret", "-"], stdin="abc")
    assert (result.exit_code, result.output) == (0, "Created REPORT_TOKEN\n")
    assert store.requests == [("POST", "/api/variables", {"name": "REPORT_TOKEN", "value": "abc", "secret": True})]


@pytest.mark.parametrize(
    ("store", "extra"),
    [(_Store(held=("REPORT_TOKEN",)), ["--secret"]), (_Store(taken=("REPORT_TOKEN",)), [])],
    ids=["secret on one you own", "a name another holds"],
)
def test_set_is_refused_with_the_servers_words_where_the_name_is_taken(
    monkeypatch: pytest.MonkeyPatch, store: _Store, extra: list[str]
) -> None:
    result = run_cli(monkeypatch, store, ["variables", "set", "REPORT_TOKEN", "--value", "abc", *extra])
    assert result.exit_code == 1
    assert "variable REPORT_TOKEN already exists" in result.output


def test_set_under_json_prints_the_servers_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    args = ["variables", "set", "REPORT_REGION", "--value", "north"]
    result = run_cli(monkeypatch, _Store(), args, json_output=True)
    assert json.loads(result.output) == _PLAIN


@pytest.mark.parametrize("source", ["file", "stdin"])
def test_set_sends_the_text_of_a_file_or_stdin_as_it_is(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str
) -> None:
    (tmp_path / "value").write_bytes(_TEXT.encode())
    given = ["--value-file", str(tmp_path / "value")] if source == "file" else ["-"]
    store = _Store(held=("REPORT_REGION",))
    result = run_cli(monkeypatch, store, ["variables", "set", "REPORT_REGION", *given], stdin=_TEXT.encode())
    assert result.exit_code == 0, result.output
    assert store.requests[0][2] == {"value": _TEXT}


@pytest.mark.parametrize(
    "given", [[], ["--value", "a", "-"], ["--value", "a", "--value-file", "f"], ["--value-file", "f", "-"]]
)
def test_set_takes_the_value_from_exactly_one_source(monkeypatch: pytest.MonkeyPatch, given: list[str]) -> None:
    store = _Store()
    result = run_cli(monkeypatch, store, ["variables", "set", "REPORT_REGION", *given])
    assert result.exit_code == 2
    assert "exactly one of --value, --value-file or -" in visible(result.output)
    assert store.requests == []


def test_set_refuses_a_value_typed_after_the_name_without_printing_it(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store()
    result = run_cli(monkeypatch, store, ["variables", "set", "REPORT_TOKEN", "hunter2"])
    assert result.exit_code == 2
    assert "hunter2" not in result.output
    assert store.requests == []


def test_delete_removes_the_variable_named(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("DELETE", "/api/variables/REPORT_REGION")
        return data_response({"name": "REPORT_REGION"})

    result = run_cli(monkeypatch, handler, ["variables", "delete", "REPORT_REGION"])
    assert result.exit_code == 0, result.output
    assert "REPORT_REGION" in result.output
