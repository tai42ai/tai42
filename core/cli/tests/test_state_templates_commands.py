"""The ``tai state-templates`` remote command group, exercised against a fake
``/api/state-templates*`` server: each command shapes its request to the door it
@covers, the document commands read their body from ``--data`` / ``--file`` / stdin and
send it in the ``{"document", "jq"}`` envelope beside the ``--jq`` file's text, and typed
errors surface as a non-zero exit carrying the server message.
"""

from __future__ import annotations

import json

import httpx
import pytest

from .ascii_locale import run_cli_under_ascii_locale
from .remote_harness import data_response, error_response, run_cli, visible


def test_list_gets_the_collection(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/state-templates"
        assert request.headers["x-api-key"] == "test-key"
        return data_response([{"name": "counters"}])

    result = run_cli(monkeypatch, handler, ["state-templates", "list"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == [{"name": "counters"}]


def test_list_prints_one_row_per_template(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {"owner": "usr-1", "owner_display_name": "Alice", "name": "counters", "attached_to_own": 2},
        {"owner": "usr-2", "owner_display_name": "Bob", "name": "labels", "attached_to_own": 0},
    ]
    result = run_cli(monkeypatch, lambda _request: data_response(rows), ["state-templates", "list"])
    assert result.exit_code == 0, result.output
    header, _separator, *printed = result.output.splitlines()
    assert header.split()[:2] == ["owner", "owner_display_name"]
    assert [row.split() for row in printed] == [["usr-1", "Alice", "counters", "2"], ["usr-2", "Bob", "labels", "0"]]


def test_get_reads_one_template(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/state-templates/counters"
        return data_response({"document": {"name": "counters", "schema": {"type": "object"}}, "jq": "def size: 1;"})

    result = run_cli(monkeypatch, handler, ["state-templates", "get", "counters"])
    assert result.exit_code == 0, result.output
    assert "counters" in result.output
    assert "def size: 1;" in result.output


def test_put_reads_data_and_omits_replace(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.url.path == "/api/state-templates/counters"
        # No --replace given: the door is called without the replace flag.
        assert "replace" not in request.url.params
        # No --jq given: the envelope carries the document alone.
        assert json.loads(request.content) == {"document": {"schema": {"type": "object"}}}
        return data_response({"name": "counters"})

    result = run_cli(
        monkeypatch,
        handler,
        ["state-templates", "put", "counters", "--data", '{"schema": {"type": "object"}}'],
    )
    assert result.exit_code == 0, result.output


def test_put_replace_sets_the_query_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["replace"] == "true"
        return data_response({"name": "counters"})

    result = run_cli(
        monkeypatch,
        handler,
        ["state-templates", "put", "counters", "--data", "{}", "--replace"],
    )
    assert result.exit_code == 0, result.output


def test_put_reads_the_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    doc = tmp_path / "template.json"
    doc.write_text('{"schema": {"type": "object"}}')

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"document": {"schema": {"type": "object"}}}
        return data_response({"name": "counters"})

    result = run_cli(monkeypatch, handler, ["state-templates", "put", "counters", "--file", str(doc)])
    assert result.exit_code == 0, result.output


def test_put_reads_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"document": {"schema": {}}}
        return data_response({"name": "counters"})

    result = run_cli(
        monkeypatch,
        handler,
        ["state-templates", "put", "counters"],
        stdin='{"schema": {}}',
    )
    assert result.exit_code == 0, result.output


def test_put_sends_the_migration_program_beside_the_document(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    program = tmp_path / "migration.jq"
    program.write_text(".total = 0")

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {
            "document": {"schema": {"type": "object"}},
            "migration": {"program": ".total = 0"},
        }
        return data_response({"template": {"name": "counters"}, "version": 2, "migrated": 5})

    argv = ["state-templates", "put", "counters", "--data", '{"schema": {"type": "object"}}', "--replace"]
    result = run_cli(monkeypatch, handler, [*argv, "--migration", str(program)])
    assert result.exit_code == 0, result.output


def test_put_sends_the_jq_file_beside_the_document(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    library = tmp_path / "counters.jq"
    library.write_text("def counters_total($params): $params.items | length;\n")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.url.path == "/api/state-templates/counters"
        assert request.url.params["replace"] == "true"
        assert json.loads(request.content) == {
            "document": {"schema": {}},
            "jq": "def counters_total($params): $params.items | length;\n",
        }
        return data_response({"name": "counters"})

    result = run_cli(
        monkeypatch,
        handler,
        ["state-templates", "put", "counters", "--data", '{"schema": {}}', "--jq", str(library), "--replace"],
    )
    assert result.exit_code == 0, result.output


def test_put_refuses_a_missing_jq_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made when the jq file is missing")

    result = run_cli(
        monkeypatch,
        handler,
        ["state-templates", "put", "counters", "--data", "{}", "--jq", str(tmp_path / "absent.jq")],
    )
    assert result.exit_code == 2, result.output
    output = visible(result.output)
    assert "--jq" in output
    assert f"cannot read '{tmp_path / 'absent.jq'}': [Errno 2] No such file or directory" in output


def test_put_rejects_both_data_and_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    doc = tmp_path / "template.json"
    doc.write_text("{}")

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made when both sources are given")

    result = run_cli(
        monkeypatch,
        handler,
        ["state-templates", "put", "counters", "--data", "{}", "--file", str(doc)],
    )
    assert result.exit_code != 0
    assert "only one of --data / --file" in visible(result.output)


def test_put_rejects_empty_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made when stdin is empty")

    result = run_cli(monkeypatch, handler, ["state-templates", "put", "counters"], stdin="   \n")
    assert result.exit_code != 0
    assert "no document on stdin" in visible(result.output)


def test_delete_hits_the_template_door(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/api/state-templates/counters"
        return data_response({"deleted": True})

    result = run_cli(monkeypatch, handler, ["state-templates", "delete", "counters"])
    assert result.exit_code == 0, result.output


def test_delete_surfaces_an_attached_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("template 'counters' is attached on state 'status'", 409)

    result = run_cli(monkeypatch, handler, ["state-templates", "delete", "counters"])
    assert result.exit_code != 0
    assert "is attached on state" in visible(result.output)


@pytest.mark.parametrize("source", ["--file", "stdin"])
def test_state_templates_put_reads_its_document_as_utf8_whatever_the_locale(tmp_path, source: str) -> None:
    document = '{"label": "caf\u00e9"}'.encode()
    (tmp_path / "doc.json").write_bytes(document)
    file_args = ["--file", str(tmp_path / "doc.json")] if source == "--file" else []
    args = ["state-templates", "put", "counters", *file_args]

    exit_code, output, bodies = run_cli_under_ascii_locale(args, stdin=document)

    assert exit_code == 0, output
    assert bodies == [{"document": {"label": "caf\u00e9"}}]


def test_put_refuses_a_document_file_that_does_not_exist(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("nothing is sent")

    argv = ["state-templates", "put", "counters", "--file", str(tmp_path / "missing.json")]
    result = run_cli(monkeypatch, handler, argv)
    assert result.exit_code == 2
    assert f"Invalid value for --file: cannot read {str(tmp_path / 'missing.json')!r}" in visible(result.output)
