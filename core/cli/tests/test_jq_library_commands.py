"""The ``tai jq-library`` remote command group, exercised against a fake
``/api/jq-library/files`` server: ``put --dir`` sends every ``*.jq`` file under the tree
keyed by its path relative to the tree, prints the server's answer, and a refused set
surfaces as a non-zero exit carrying the server message.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from .remote_harness import data_response, error_response, run_cli, visible


def _tree(root: Path, files: dict[str, str]) -> Path:
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def test_put_sends_every_jq_file_keyed_by_its_relative_path(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    tree = _tree(
        tmp_path / "lib",
        {
            "words.jq": 'def shout: ascii_upcase + "!";\n',
            "text/trim.jq": 'def trim_both: ltrimstr(" ") | rtrimstr(" ");\n',
            "text/deep/pad.jq": 'def pad: "[" + . + "]";\n',
            "README.md": "not a library file\n",
            "text/notes.txt": "not a library file\n",
        },
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.url.path == "/api/jq-library/files"
        assert request.headers["x-api-key"] == "test-key"
        assert json.loads(request.content) == {
            "files": {
                "words.jq": 'def shout: ascii_upcase + "!";\n',
                "text/trim.jq": 'def trim_both: ltrimstr(" ") | rtrimstr(" ");\n',
                "text/deep/pad.jq": 'def pad: "[" + . + "]";\n',
            }
        }
        return data_response({"written": ["text/deep/pad.jq"], "deleted": ["old.jq"], "kept": 2})

    result = run_cli(monkeypatch, handler, ["jq-library", "put", "--dir", str(tree)], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"written": ["text/deep/pad.jq"], "deleted": ["old.jq"], "kept": 2}


def test_put_of_a_tree_without_jq_files_sends_the_empty_set(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    tree = _tree(tmp_path / "lib", {"README.md": "no library files here\n"})

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"files": {}}
        return data_response({"written": [], "deleted": ["words.jq"], "kept": 0})

    result = run_cli(monkeypatch, handler, ["jq-library", "put", "--dir", str(tree)])
    assert result.exit_code == 0, result.output
    assert "words.jq" in visible(result.output)


def test_put_refuses_a_missing_directory(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made when the directory is missing")

    result = run_cli(monkeypatch, handler, ["jq-library", "put", "--dir", str(tmp_path / "absent")])
    assert result.exit_code != 0
    assert "absent" in visible(result.output)


def test_put_requires_the_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made without --dir")

    result = run_cli(monkeypatch, handler, ["jq-library", "put"])
    assert result.exit_code != 0
    assert "--dir" in visible(result.output)


def test_put_surfaces_a_refused_set(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    tree = _tree(tmp_path / "lib", {"calls.jq": "def calls_missing: missing_def;\n"})

    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("jq library file 'calls.jq': missing_def/0 is not defined", 422)

    result = run_cli(monkeypatch, handler, ["jq-library", "put", "--dir", str(tree)])
    assert result.exit_code != 0
    assert "missing_def/0 is not defined" in visible(result.output)
