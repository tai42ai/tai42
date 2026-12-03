"""``tai session files`` exercised against a fake ``/api/*`` server: a file, a folder as a tar, a listing."""

from __future__ import annotations

import io
import tarfile
from pathlib import Path

import httpx
import pytest

from .remote_harness import data_response, run_cli

_ID = "0b9e4c7e-0000-4000-8000-000000000001"
_ROUTE = f"/api/sessions/{_ID}/files/"


def test_put_sends_a_file_s_bytes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    local = tmp_path / "notes.txt"
    local.write_bytes(b"hello")
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("PUT", f"{_ROUTE}notes.txt")
        seen["type"] = request.headers["content-type"]
        seen["body"] = request.content
        return data_response({"path": "notes.txt", "bytes": 5})

    result = run_cli(monkeypatch, handler, ["session", "files", "put", _ID, str(local), "notes.txt"])
    assert result.exit_code == 0, result.output
    assert seen == {"type": "application/octet-stream", "body": b"hello"}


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
