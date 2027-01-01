"""``tai backup`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json

import httpx
import pytest

from .remote_harness import data_response, error_response, run_cli, visible


def test_backup_export_streams_raw_document(monkeypatch: pytest.MonkeyPatch) -> None:
    document = {"version": 1, "created_at": "t", "sections": {"access_control": {}}, "errors": {}}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/backup/export"
        assert json.loads(request.content) == {"sections": ["access_control"]}
        # A download route: the body is the RAW document, not a {"data": ...} envelope.
        return httpx.Response(200, json=document, headers={"content-disposition": 'attachment; filename="b.json"'})

    result = run_cli(monkeypatch, handler, ["backup", "export", "--section", "access_control"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == document


@pytest.mark.parametrize(
    "body",
    [
        pytest.param('{"sections": {"a": "é"}, "errors": {}}\n'.encode("utf-16"), id="not UTF-8"),
        pytest.param(b'{"sections": {"a": "\\u001b[31m"}, "errors": {}}\n', id="an escaped ANSI sequence"),
        pytest.param(b'{"sections": {},\n "errors": {}}', id="no final line break"),
    ],
)
def test_backup_export_writes_the_bytes_the_server_sent(monkeypatch: pytest.MonkeyPatch, body: bytes) -> None:
    result = run_cli(
        monkeypatch, lambda r: httpx.Response(200, content=body), ["backup", "export", "--section", "access_control"]
    )
    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == body


def test_backup_export_section_errors_reach_stderr_and_exit_nonzero(monkeypatch: pytest.MonkeyPatch) -> None:
    document = {
        "version": 1,
        "created_at": "t",
        "sections": {"access_control": {}},
        "errors": {"templates": "Template 'logo.png' is not a text template: binary content"},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=document, headers={"content-disposition": 'attachment; filename="b.json"'})

    result = run_cli(
        monkeypatch, handler, ["backup", "export", "--section", "access_control", "--section", "templates"]
    )
    assert result.exit_code == 1
    # The document still reaches stdout, so a redirect keeps the sections that did export.
    assert json.loads(result.stdout) == document
    assert (
        "backup section 'templates' failed to export: Template 'logo.png' is not a text template: binary content"
        in result.stderr
    )


def test_backup_export_keeps_a_section_errors_line_breaks_and_tabs_on_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    document = {"version": 1, "sections": {}, "errors": {"templates": "line one\n\tline two\x1b"}}
    result = run_cli(
        monkeypatch, lambda r: httpx.Response(200, json=document), ["backup", "export", "--section", "templates"]
    )
    assert (result.exit_code, result.stderr) == (
        1,
        "backup section 'templates' failed to export: line one\n\tline two\n",
    )


@pytest.mark.parametrize(
    ("terminal", "end", "stdout_end"),
    [(True, "", "\n"), (True, "\n", "\n"), (False, "", "")],
    ids=["a terminal", "a terminal, the document's own line break", "redirected"],
)
def test_backup_export_starts_the_errors_on_their_own_line_of_a_terminal(
    monkeypatch: pytest.MonkeyPatch, terminal: bool, end: str, stdout_end: str
) -> None:
    body = '{"sections": {}, "errors": {"templates": "store down"}}'
    monkeypatch.setattr("tai42_cli.commands.backup._stdout_is_terminal", lambda: terminal)
    result = run_cli(
        monkeypatch,
        lambda r: httpx.Response(200, content=(body + end).encode()),
        ["backup", "export", "--section", "templates"],
    )
    assert result.stdout == body + stdout_end
    assert result.stderr == "backup section 'templates' failed to export: store down\n"


def test_backup_export_error_surfaces(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("unknown section(s): bogus", 400)

    result = run_cli(monkeypatch, handler, ["backup", "export", "--section", "bogus"])
    assert result.exit_code != 0
    assert "unknown section" in result.output


def test_backup_sections_renders(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/backup/sections"
        return data_response([{"name": "access_control", "secret": False}])

    result = run_cli(monkeypatch, handler, ["backup", "sections"])
    assert result.exit_code == 0, result.output
    assert "access_control" in result.output


def test_backup_import_posts_document(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    document = {"version": 1, "sections": {"access_control": {}}}
    backup_file = tmp_path / "backup.json"
    backup_file.write_text(json.dumps(document), encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/backup/import"
        assert json.loads(request.content) == {"document": document, "sections": ["access_control"]}
        return data_response({"ok": True, "sections": {"access_control": {"updated": 1, "notes": []}}})

    result = run_cli(monkeypatch, handler, ["backup", "import", str(backup_file), "--section", "access_control"])
    assert result.exit_code == 0, result.output


def test_backup_import_rejects_malformed_json_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    backup_file = tmp_path / "backup.json"
    backup_file.write_text("{not json", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
        return data_response({})

    result = run_cli(monkeypatch, handler, ["backup", "import", str(backup_file), "--section", "access_control"])
    assert result.exit_code == 2, result.output
    output = visible(result.output)
    assert "FILE" in output
    assert "must be valid JSON: Expecting property name enclosed in double quotes" in output


_IMPORTED = {
    "ok": True,
    "sections": {
        "manifest": {"updated": 1, "notes": []},
        "versioned_documents": {"updated": 2, "notes": ["preset 'a' (version 3): first line", "second line"]},
    },
}


@pytest.mark.parametrize("json_output", [False, True])
def test_backup_import_prints_each_section_s_notes_after_the_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path, json_output: bool
) -> None:
    backup_file = tmp_path / "backup.json"
    backup_file.write_text("{}", encoding="utf-8")
    argv = ["backup", "import", str(backup_file), "--section", "manifest", "--section", "versioned_documents"]

    result = run_cli(monkeypatch, lambda _request: data_response(_IMPORTED), argv, json_output=json_output)

    assert result.exit_code == 0, result.output
    if json_output:
        assert json.loads(result.output) == _IMPORTED
    else:
        assert result.output.splitlines()[-3].startswith("sections")
        assert result.output.splitlines()[-2:] == [
            "versioned_documents: preset 'a' (version 3): first line",
            "versioned_documents: second line",
        ]


@pytest.mark.parametrize("json_output", [False, True])
def test_backup_import_prints_the_report_and_its_notes_then_exits_nonzero_when_a_section_errored(
    monkeypatch: pytest.MonkeyPatch, tmp_path, json_output: bool
) -> None:
    backup_file = tmp_path / "backup.json"
    backup_file.write_text("{}", encoding="utf-8")
    answer = {
        "ok": False,
        "sections": {
            "manifest": {"updated": 1, "errors": [], "notes": ["restored"]},
            "env": {"updated": 0, "errors": ["key 'A' is refused"], "notes": []},
        },
    }
    argv = ["backup", "import", str(backup_file), "--section", "manifest", "--section", "env"]

    result = run_cli(monkeypatch, lambda _request: data_response(answer), argv, json_output=json_output)

    assert result.exit_code == 1, result.output
    if json_output:
        assert json.loads(result.output) == answer
    else:
        assert "key 'A' is refused" in visible(result.output)
        assert result.output.splitlines()[-1] == "manifest: restored"


_FILES_ROUTE = "/api/backup/publication-files"


def test_backup_export_files_writes_the_archive_the_server_sent(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    archive = b"\x00tar\xff" * 40_000

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", _FILES_ROUTE)
        return httpx.Response(200, content=archive, headers={"content-type": "application/x-tar"})

    target = tmp_path / "files.tar"
    result = run_cli(monkeypatch, handler, ["backup", "export-files", str(target)], json_output=True)
    assert result.exit_code == 0, result.output
    assert target.read_bytes() == archive
    assert json.loads(result.output) == {"file": str(target)}


def test_backup_export_files_refused_by_the_server_leaves_the_local_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    target = tmp_path / "files.tar"
    target.write_bytes(b"earlier")
    result = run_cli(monkeypatch, lambda _r: error_response("not yours", 403), ["backup", "export-files", str(target)])
    assert result.exit_code == 1, result.output
    assert target.read_bytes() == b"earlier"


def test_backup_export_files_names_a_file_it_cannot_write(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    target = tmp_path / "missing" / "files.tar"
    result = run_cli(monkeypatch, lambda _r: httpx.Response(200, content=b"x"), ["backup", "export-files", str(target)])
    assert result.exit_code == 1, result.output
    assert "No such file or directory" in result.stderr


@pytest.mark.parametrize(
    ("argv", "mode"), [([], "skip"), (["--mode", "skip"], "skip"), (["--mode", "overwrite"], "overwrite")]
)
def test_backup_import_files_sends_the_archive_as_it_is(
    monkeypatch: pytest.MonkeyPatch, tmp_path, argv: list[str], mode: str
) -> None:
    source = tmp_path / "files.tar"
    source.write_bytes(b"\x00tar\xff\n" * 40_000)
    report = {"written": 2, "skipped": 1, "refused": []}

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("POST", _FILES_ROUTE)
        assert dict(request.url.params) == {"mode": mode}
        assert request.headers["content-type"] == "application/x-tar"
        assert request.read() == source.read_bytes()
        return data_response(report)

    result = run_cli(monkeypatch, handler, ["backup", "import-files", str(source), *argv], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == report


def test_backup_import_files_prints_the_report_and_exits_nonzero_when_an_entry_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    source = tmp_path / "files.tar"
    source.write_bytes(b"tar")
    report = {"written": 0, "skipped": 0, "refused": ["notes/a.txt"]}
    result = run_cli(monkeypatch, lambda _r: data_response(report), ["backup", "import-files", str(source)])
    assert result.exit_code == 1, result.output
    assert "notes/a.txt" in result.output


def test_backup_import_files_refuses_a_file_it_cannot_read(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
        raise AssertionError("no request is sent")

    result = run_cli(monkeypatch, handler, ["backup", "import-files", str(tmp_path / "missing.tar")])
    assert result.exit_code == 2, result.output
    assert "cannot read" in visible(result.output)
