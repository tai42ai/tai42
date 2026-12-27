"""``tai session files`` exercised against a fake ``/api/*`` server: a file, a directory as a tar, a listing."""

from __future__ import annotations

import io
import json
import os
import tarfile
from pathlib import Path

import httpx
import pytest

from .remote_harness import data_response, error_response, run_cli, visible

_ID = "0b9e4c7e-0000-4000-8000-000000000001"
_ROUTE = f"/api/sessions/{_ID}/files/"


def test_put_sends_a_file_s_bytes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    local = tmp_path / "notes.txt"
    local.write_bytes(b"hello")
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("PUT", f"{_ROUTE}notes.txt")
        seen["type"] = request.headers["content-type"]
        seen["encoding"] = request.headers["transfer-encoding"]
        seen["body"] = request.content
        return data_response({"path": "notes.txt", "bytes": 5})

    result = run_cli(monkeypatch, handler, ["session", "files", "put", _ID, str(local), "notes.txt"])
    assert result.exit_code == 0, result.output
    assert seen == {"type": "application/octet-stream", "encoding": "chunked", "body": b"hello"}


def test_put_sends_a_folder_as_a_tar_rooted_at_its_content(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    folder = tmp_path / "skills"
    folder.mkdir()
    (folder / "a.md").write_bytes(b"a")
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["type"] = request.headers["content-type"]
        with tarfile.open(fileobj=io.BytesIO(request.content)) as archive:
            seen["names"] = archive.getnames()
        return data_response({"path": ".skills", "bytes": len(request.content)})

    result = run_cli(monkeypatch, handler, ["session", "files", "put", _ID, str(folder), ".skills"])
    assert result.exit_code == 0, result.output
    assert seen == {"type": "application/x-tar", "names": ["a.md"]}


def test_get_writes_a_file_and_unpacks_a_directory_by_the_answer_s_content_type(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        info = tarfile.TarInfo("b.md")
        info.size = 1
        archive.addfile(info, io.BytesIO(b"b"))

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept"] == "application/octet-stream, application/x-tar"
        if request.url.path.endswith("/dir"):
            return httpx.Response(200, content=buffer.getvalue(), headers={"content-type": "application/x-tar"})
        return httpx.Response(200, content=b"report", headers={"content-type": "application/octet-stream"})

    result = run_cli(monkeypatch, handler, ["session", "files", "get", _ID, "report.md", str(tmp_path / "r.md")])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "r.md").read_bytes() == b"report"
    result = run_cli(monkeypatch, handler, ["session", "files", "get", _ID, "dir", str(tmp_path / "d")])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "d" / "b.md").read_bytes() == b"b"


def test_list_asks_for_the_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == _ROUTE
        assert request.headers["accept"] == "application/json"
        entry = {"name": "AGENTS.md", "kind": "file", "bytes": 3, "modified_at": "2026-01-01T00:00:00Z"}
        return data_response({"entries": [entry]})

    result = run_cli(monkeypatch, handler, ["session", "files", "list", _ID])
    assert result.exit_code == 0, result.output
    assert "AGENTS.md" in result.output


def test_get_without_a_local_path_writes_the_workspace_file_s_name_here(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"report")

    monkeypatch.chdir(tmp_path)
    result = run_cli(monkeypatch, handler, ["session", "files", "get", _ID, "out/report.md"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "report.md").read_bytes() == b"report"


def _tar(*members: tuple[str, bytes, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, kind, data in members:
            info = tarfile.TarInfo(name)
            info.type, info.size, info.linkname = kind, len(data), "absent"
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _get(monkeypatch: pytest.MonkeyPatch, response: httpx.Response, *args: str, json_output: bool = False):
    command = ["session", "files", "get", _ID, *args]
    return run_cli(monkeypatch, lambda _request: response, command, json_output=json_output)


def _tar_response(*members: tuple[str, bytes, bytes]) -> httpx.Response:
    return httpx.Response(200, content=_tar(*members), headers={"content-type": "application/x-tar"})


def test_put_of_a_directory_with_an_entry_that_cannot_be_read_fails_with_its_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def unreadable(folder: object) -> object:
        raise PermissionError(13, "Permission denied", str(folder))

    monkeypatch.setattr(os, "scandir", unreadable)
    result = run_cli(
        monkeypatch, lambda request: data_response({}), ["session", "files", "put", _ID, str(tmp_path), "notes"]
    )
    assert result.exit_code == 1
    assert "Permission denied" in result.stderr


def test_get_of_a_directory_without_a_local_path_lands_under_its_name_here(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    result = _get(monkeypatch, _tar_response(("b.md", tarfile.REGTYPE, b"b")), "out/notes")
    assert (result.exit_code, result.output) == (0, "out/notes -> notes\n")
    assert (tmp_path / "notes" / "b.md").read_bytes() == b"b"


def test_get_prints_one_object_under_json(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    local = str(tmp_path / "r.md")
    result = _get(monkeypatch, httpx.Response(200, content=b"new"), "out/r.md", local, json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"path": "out/r.md", "local": local}


def test_get_replaces_a_file_and_a_refused_get_leaves_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    local = tmp_path / "r.md"
    local.write_bytes(b"the old and longer text")
    result = _get(monkeypatch, error_response("r.md is not in the workspace", 404), "r.md", str(local))
    assert result.exit_code == 1
    assert "r.md is not in the workspace" in result.stderr
    assert local.read_bytes() == b"the old and longer text"
    result = _get(monkeypatch, httpx.Response(200, content=b"new"), "r.md", str(local))
    assert result.exit_code == 0, result.output
    assert local.read_bytes() == b"new"


@pytest.mark.parametrize(
    ("name", "kind", "reason"),
    [
        ("../e\x1b[31mvil", tarfile.REGTYPE, "outside the destination"),
        ("link", tarfile.LNKTYPE, "hard link to 'absent', which is not there"),
    ],
)
def test_get_prints_a_refused_member_and_keeps_the_members_before_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, kind: bytes, reason: str
) -> None:
    response = _tar_response(("ok", tarfile.REGTYPE, b"ok"), (name, kind, b""), ("after", tarfile.REGTYPE, b"after"))
    result = _get(monkeypatch, response, "dir", str(tmp_path / "d"))
    assert result.exit_code == 1
    assert reason in result.stderr
    assert "\x1b" not in result.stderr
    assert "->" not in result.stdout
    assert [path.name for path in (tmp_path / "d").iterdir()] == ["ok"]


@pytest.mark.parametrize("path", ["", "/"])
def test_get_of_the_whole_workspace_without_a_local_path_is_refused_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, path: str
) -> None:
    (tmp_path / "README.md").write_text("mine")
    monkeypatch.chdir(tmp_path)
    result = _get(monkeypatch, _tar_response(("README.md", tarfile.REGTYPE, b"theirs")), path)
    assert result.exit_code == 2
    assert "give the local directory it lands in" in visible(result.stderr)
    assert [(entry.name, entry.read_text()) for entry in tmp_path.iterdir()] == [("README.md", "mine")]


def test_get_of_the_whole_workspace_lands_in_the_local_directory_given(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result = _get(monkeypatch, _tar_response(("README.md", tarfile.REGTYPE, b"theirs")), "", str(tmp_path / "all"))
    assert result.exit_code == 0, result.output
    assert (tmp_path / "all" / "README.md").read_bytes() == b"theirs"
