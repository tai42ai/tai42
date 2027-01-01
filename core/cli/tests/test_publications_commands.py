"""``tai publications`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json
from email.message import Message
from email.parser import BytesParser
from pathlib import Path
from typing import IO, cast

import httpx
import pytest

from .remote_harness import Handler, data_response, error_response, field_table, run_cli, table_cell, visible

_PUBLISHED = {
    "version": 3,
    "created_at": "t",
    "body": {"kind": "files", "store": "s", "preview": "abcd2345"},
    "is_live": True,
    "is_test": False,
    "preview_answers": True,
    "preview_address": "https://docs--abcd2345.example.com",
    "address": "https://docs.example.com",
}


def _answers(seen: list[httpx.Request], answer: object = None) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        request.read()
        seen.append(request)
        return data_response({} if answer is None else answer)

    return handler


def _no_request(_request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
    raise AssertionError("no request is sent")


def _form_parts(request: httpx.Request) -> tuple[dict[str, str], dict[str, bytes]]:
    """The form's ordinary parts by name, and its files by filename."""
    head = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
    message = BytesParser().parsebytes(head + request.content)
    fields: dict[str, str] = {}
    files: dict[str, bytes] = {}
    for part in cast(list[Message], message.get_payload()):
        content = cast(bytes, part.get_payload(decode=True))
        filename = part.get_filename()
        if filename is None:
            fields[cast(str, part.get_param("name", header="content-disposition"))] = content.decode()
        else:
            files[filename] = content
    return fields, files


@pytest.mark.parametrize(
    ("argv", "method", "path", "body"),
    [
        (["get", "docs"], "GET", "/api/publications/docs", None),
        (["delete", "docs"], "DELETE", "/api/publications/docs", None),
        (["get-version", "docs", "2"], "GET", "/api/publications/docs/versions/2", None),
        (["go-live", "docs", "2"], "POST", "/api/publications/docs/live", {"version": 2}),
        (["rename", "docs", "handbook"], "POST", "/api/publications/docs/rename", {"new_name": "handbook"}),
        (
            ["settings", "docs", "--body", '{"domain": null, "tools": ["echo"]}'],
            "PUT",
            "/api/publications/docs/settings",
            {"domain": None, "tools": ["echo"]},
        ),
        (["info"], "GET", "/api/publishing", None),
        (["create", "docs", "--kind", "files"], "POST", "/api/publications", {"name": "docs", "kind": "files"}),
        (
            ["create", "help", "--kind", "chat", "--target", "line", "--body", '{"domain": "help.example.com"}'],
            "POST",
            "/api/publications",
            {"name": "help", "kind": "chat", "target": "line", "domain": "help.example.com"},
        ),
    ],
)
def test_each_command_calls_its_route(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], method: str, path: str, body: dict | None
) -> None:
    seen: list[httpx.Request] = []
    result = run_cli(monkeypatch, _answers(seen), ["publications", *argv])
    assert result.exit_code == 0, result.output
    (request,) = seen
    assert (request.method, request.url.path) == (method, path)
    assert (json.loads(request.content) if request.content else None) == body


def test_delete_prints_the_name_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _answers([], {"name": "docs"}), ["publications", "delete", "docs"])
    assert result.exit_code == 0, result.output
    assert field_table(result.output) == {"name": "docs"}


@pytest.mark.parametrize("member", ["name", "kind", "target"])
def test_create_refuses_a_body_that_repeats_what_the_command_line_gives(
    monkeypatch: pytest.MonkeyPatch, member: str
) -> None:
    argv = ["create", "help", "--kind", "chat", "--target", "line", "--body", json.dumps({member: "other"})]
    result = run_cli(monkeypatch, _no_request, ["publications", *argv])
    assert result.exit_code == 2, result.output
    assert f"{member} given on the command line too" in visible(result.output)


@pytest.mark.parametrize("json_output", [False, True])
def test_list_shows_the_publications_of_the_kind_named(monkeypatch: pytest.MonkeyPatch, json_output: bool) -> None:
    rows = [{"name": "docs", "kind": "files"}, {"name": "board", "kind": "app"}]
    everything = run_cli(monkeypatch, _answers([], {"items": rows}), ["publications", "list"], json_output=json_output)
    assert everything.exit_code == 0, everything.output
    assert "docs" in everything.output
    assert "board" in everything.output

    argv = ["publications", "list", "--kind", "app"]
    apps = run_cli(monkeypatch, _answers([], {"items": rows}), argv, json_output=json_output)
    assert apps.exit_code == 0, apps.output
    assert "docs" not in apps.output
    assert "board" in apps.output


def test_versions_prints_the_source_the_place_and_the_preview_address(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = {"type": "stored", "stored": "site/"}
    rows = [{**_PUBLISHED, "body": {"kind": "files", "store": "s", "source": stored}}]
    result = run_cli(monkeypatch, _answers([], rows), ["publications", "versions", "docs"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0].split() == ["version", "source", "is_live", "is_test", "preview_address"]
    assert table_cell(result.output, "version") == "3"
    assert json.loads(table_cell(result.output, "source")) == stored
    assert table_cell(result.output, "is_live") == "true"
    assert table_cell(result.output, "is_test") == "false"
    assert table_cell(result.output, "preview_address") == _PUBLISHED["preview_address"]


def test_versions_prints_a_version_with_no_content(monkeypatch: pytest.MonkeyPatch) -> None:
    created = {"version": 1, "body": {"kind": "files", "store": "s"}, "is_live": True, "is_test": False}
    result = run_cli(monkeypatch, _answers([], [created]), ["publications", "versions", "docs"])
    assert result.exit_code == 0, result.output
    assert table_cell(result.output, "source") == ""
    assert table_cell(result.output, "preview_address") == ""


def test_versions_json_is_the_raw_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _answers([], [_PUBLISHED]), ["publications", "versions", "docs"], json_output=True)
    assert json.loads(result.output) == [_PUBLISHED]


@pytest.mark.parametrize(
    ("argv", "sent"),
    [
        (["--session", "s1", "--path", "site"], {"session": "s1", "path": "site"}),
        (["--stored", "site/index.html"], {"stored": "site/index.html"}),
        (["--stored", "site", "--not-live"], {"stored": "site", "live": False}),
        (
            ["--session", "s1", "--path", "app", "--kind", "app", "--start", "python app.py", "--port", "8080"],
            {"session": "s1", "path": "app", "kind": "app", "start": "python app.py", "port": 8080},
        ),
    ],
)
def test_publish_sends_a_session_or_a_stored_source_as_json(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], sent: dict
) -> None:
    seen: list[httpx.Request] = []
    result = run_cli(monkeypatch, _answers(seen, _PUBLISHED), ["publications", "publish", "docs", *argv])
    assert result.exit_code == 0, result.output
    (request,) = seen
    assert (request.method, request.url.path) == ("POST", "/api/publications/docs/versions")
    assert json.loads(request.content) == sent


def test_publish_prints_the_version_the_address_and_the_preview_address(monkeypatch: pytest.MonkeyPatch) -> None:
    argv = ["publications", "publish", "docs", "--stored", "site"]
    result = run_cli(monkeypatch, _answers([], _PUBLISHED), argv)
    assert result.exit_code == 0, result.output
    assert field_table(result.output) == {
        "version": "3",
        "address": _PUBLISHED["address"],
        "preview_address": _PUBLISHED["preview_address"],
    }
    raw = run_cli(monkeypatch, _answers([], _PUBLISHED), argv, json_output=True)
    assert json.loads(raw.output) == _PUBLISHED


def test_publish_uploads_each_local_file_at_its_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "below").mkdir()
    page, picture = tmp_path / "index.html", tmp_path / "below" / "logo.png"
    page.write_bytes(b"<p>hi</p>")
    picture.write_bytes(b"\x89PNG\r\n\x00\xff")
    seen: list[httpx.Request] = []
    argv = ["publications", "publish", "docs", "--file", str(page), "--file", str(picture)]
    result = run_cli(monkeypatch, _answers(seen, _PUBLISHED), argv)
    assert result.exit_code == 0, result.output
    assert (seen[0].method, seen[0].url.path) == ("POST", "/api/publications/docs/versions")
    assert _form_parts(seen[0]) == ({}, {"index.html": b"<p>hi</p>", "logo.png": b"\x89PNG\r\n\x00\xff"})


def test_publish_uploads_a_folder_s_files_at_their_paths_below_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "shared.css").write_bytes(b"css")
    site = tmp_path / "site"
    (site / "a" / "b").mkdir(parents=True)
    (site / "index.html").write_bytes(b"home")
    (site / "a" / "b" / "page one.html").write_bytes(b"one")
    (site / "linked").symlink_to(elsewhere)
    seen: list[httpx.Request] = []
    argv = ["publications", "publish", "docs", "--folder", str(site), "--not-live", "--kind", "files"]
    result = run_cli(monkeypatch, _answers(seen, _PUBLISHED), argv)
    assert result.exit_code == 0, result.output
    assert _form_parts(seen[0]) == (
        {"live": "false", "kind": "files"},
        {"index.html": b"home", "a/b/page one.html": b"one", "linked/shared.css": b"css"},
    )


def test_publish_sends_the_start_and_the_port_beside_an_upload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "app.py").write_bytes(b"")
    seen: list[httpx.Request] = []
    argv = ["publications", "publish", "board", "--folder", str(tmp_path), "--start", "python app.py", "--port", "8080"]
    result = run_cli(monkeypatch, _answers(seen, _PUBLISHED), argv)
    assert result.exit_code == 0, result.output
    assert _form_parts(seen[0]) == ({"start": "python app.py", "port": "8080"}, {"app.py": b""})


def test_publish_refuses_a_folder_with_no_file_and_one_that_is_not_there(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    empty = tmp_path / "empty"
    (empty / "below").mkdir(parents=True)
    for folder, words in ((empty, "upload at least one file"), (tmp_path / "missing", "cannot read")):
        result = run_cli(monkeypatch, _no_request, ["publications", "publish", "docs", "--folder", str(folder)])
        assert result.exit_code == 2, result.output
        assert words in visible(result.output)


@pytest.mark.parametrize("option", ["--file", "--folder"])
def test_publish_names_a_file_it_cannot_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, option: str) -> None:
    gone = tmp_path / "gone.html"
    gone.symlink_to(tmp_path / "nowhere")
    source = gone if option == "--file" else tmp_path
    argv = ["publications", "publish", "docs", option, str(source)]
    result = run_cli(monkeypatch, _answers([], _PUBLISHED), argv)
    assert result.exit_code == 1, result.output
    assert "No such file or directory" in result.stderr
    assert "gone.html" in result.stderr


def test_publish_holds_one_local_file_open_at_a_time(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for number in range(5):
        (tmp_path / f"{number}.txt").write_bytes(b"x" * 100_000)
    opened: list[IO[bytes]] = []
    path_open = Path.open

    def recorded_open(path: Path, mode: str) -> IO[bytes]:
        assert all(earlier.closed for earlier in opened)
        file = cast(IO[bytes], path_open(path, mode))
        opened.append(file)
        return file

    monkeypatch.setattr(Path, "open", recorded_open)
    argv = ["publications", "publish", "docs", "--folder", str(tmp_path)]
    result = run_cli(monkeypatch, _answers([], _PUBLISHED), argv)
    assert result.exit_code == 0, result.output
    assert [file.closed for file in opened] == [True] * 5


@pytest.mark.parametrize(
    ("argv", "words"),
    [
        ([], "give one source"),
        (["--stored", "a", "--session", "s1", "--path", "b"], "give one source"),
        (["--stored", "a", "--file", "b"], "give one source"),
        (["--file", "a", "--folder", "b"], "give one source"),
        (["--path", "b"], "give one source"),
        (["--session", "s1"], "--session and --path go together"),
        (["--stored", "a", "--path", "b"], "--session and --path go together"),
    ],
)
def test_publish_takes_exactly_one_source(monkeypatch: pytest.MonkeyPatch, argv: list[str], words: str) -> None:
    result = run_cli(monkeypatch, _no_request, ["publications", "publish", "docs", *argv])
    assert result.exit_code == 2, result.output
    assert words in visible(result.output)


def test_publish_prints_the_server_s_refusal_of_an_upload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    refusal = "the files are 9 bytes; a version may be at most 8"
    (tmp_path / "index.html").write_bytes(b"<p>hi</p>")
    argv = ["publications", "publish", "docs", "--folder", str(tmp_path)]
    result = run_cli(monkeypatch, lambda _request: error_response(refusal, 413), argv)
    assert result.exit_code == 1, result.output
    assert refusal in result.output


_LANES = {
    "live": {
        "state": "failed",
        "version": 3,
        "held_version": 2,
        "held_profile": "small",
        "started_at": "2030-01-01T00:00:00Z",
        "start_error": "exited 1",
        "start_output": "line one\nline two",
    },
    "test": {"state": "nothing published"},
}


def test_app_prints_both_lanes_and_their_start_output(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _answers([], _LANES), ["publications", "app", "board"])
    assert result.exit_code == 0, result.output
    header, _, live, test, *output = result.output.splitlines()
    assert header.split() == ["lane", "state", "version", "held_version", "held_profile", "started_at", "start_error"]
    assert live.split() == ["live", "failed", "3", "2", "small", "2030-01-01T00:00:00Z", "exited", "1"]
    assert test.split() == ["test", "nothing", "published"]
    assert output == ["", "live start output:", "line one", "line two"]


def test_app_json_is_the_raw_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _answers([], _LANES), ["publications", "app", "board"], json_output=True)
    assert json.loads(result.output) == _LANES


def test_info_prints_the_domain_its_source_and_the_kinds(monkeypatch: pytest.MonkeyPatch) -> None:
    facts = {
        "domain": "example.com",
        "source": "setting",
        "base_url": "https://tai.example.net",
        "kinds": [{"name": "chat", "label": "Chat", "target_help": "h"}],
    }
    result = run_cli(monkeypatch, _answers([], facts), ["publications", "info"])
    assert result.exit_code == 0, result.output
    table = field_table(result.output)
    assert (table["domain"], table["source"]) == ("example.com", "setting")
    assert table["base_url"] == "https://tai.example.net"
    assert json.loads(table["kinds"]) == facts["kinds"]


def test_info_prints_the_refusal_while_publishing_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = "publishing requires TAI_PUBLIC_BASE_URL to be set"
    result = run_cli(monkeypatch, lambda _request: error_response(refusal, 501), ["publications", "info"])
    assert result.exit_code == 1, result.output
    assert refusal in result.output
