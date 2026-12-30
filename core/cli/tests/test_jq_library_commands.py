"""The ``tai jq-library`` remote command group, exercised against a fake
``/api/jq-library/files`` server: ``list`` and ``get`` read the files in reach, ``put --dir``
sends every ``*.jq`` file under the tree keyed by its path relative to the tree and prints the
server's answer, and a refused set surfaces as a non-zero exit carrying the server message.
"""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path

import httpx
import pytest

from .remote_harness import data_response, error_response, run_cli, visible

_OWN = {
    "owner": "usr-1",
    "owner_display_name": "Alice",
    "enabled": True,
    "transferred_by": None,
    "transferred_at": None,
    "key": "util/strings.jq",
    "text": "def shout: ascii_upcase;\n",
    "source": "def shout: {{ 'ascii_upcase' }};\r\n# \u00e9\x1b[31m",
}
_SHARED = {
    "owner": "usr-2",
    "owner_display_name": "Bob",
    "enabled": False,
    "transferred_by": None,
    "transferred_at": None,
    "key": "helpers.jq",
    "text": "def one: 1;",
    "source": None,
}


def _serve_files(request: httpx.Request) -> httpx.Response:
    assert request.method == "GET"
    assert request.url.path == "/api/jq-library/files"
    return data_response([_SHARED, _OWN])


def test_list_prints_one_row_per_file_with_its_key_and_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _serve_files, ["jq-library", "list"])
    assert result.exit_code == 0, result.output
    header, _separator, *printed = result.output.splitlines()
    assert header.split() == ["key", "owner", "owner_display_name", "enabled"]
    assert [row.split() for row in printed] == [
        ["helpers.jq", "usr-2", "Bob", "false"],
        ["util/strings.jq", "usr-1", "Alice", "true"],
    ]


def test_list_json_is_the_raw_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _serve_files, ["jq-library", "list"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == [_SHARED, _OWN]


def test_get_prints_the_callers_own_file_exactly_as_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _serve_files, ["jq-library", "get", "util/strings.jq"])
    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == str(_OWN["source"]).encode()


def test_get_prints_the_copy_of_anothers_file(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _serve_files, ["jq-library", "get", "helpers.jq"])
    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == b"def one: 1;"


def test_get_json_is_the_files_row(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _serve_files, ["jq-library", "get", "helpers.jq"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == _SHARED


def test_get_refuses_a_key_no_file_in_reach_has(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _serve_files, ["jq-library", "get", "absent.jq"])
    assert result.exit_code == 2, result.output
    assert "unknown jq library file: 'absent.jq'" in visible(result.output)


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

    absent = tmp_path / "absent"
    result = run_cli(monkeypatch, handler, ["jq-library", "put", "--dir", str(absent)])
    assert result.exit_code == 2, result.output
    assert f"cannot read '{absent}': [Errno 2] No such file or directory: '{absent}'" in visible(result.output)


def test_put_refuses_a_tree_with_a_folder_it_cannot_read(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    tree = _tree(tmp_path / "lib", {"words.jq": "def shout: 1;\n", "text/trim.jq": "def trim_both: 2;\n"})
    locked = tree / "text"
    scandir = os.scandir

    def scandir_refusing_the_locked_folder(path):
        if Path(path) == locked:
            raise PermissionError(13, "Permission denied", str(path))
        return scandir(path)

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made when a folder of the tree cannot be read")

    monkeypatch.setattr(os, "scandir", scandir_refusing_the_locked_folder)
    result = run_cli(monkeypatch, handler, ["jq-library", "put", "--dir", str(tree)])
    assert result.exit_code == 2, result.output
    assert f"cannot read '{tree}': [Errno 13] Permission denied: '{locked}'" in visible(result.output)


def _refuse_put(request: httpx.Request) -> httpx.Response:
    raise AssertionError("no request should be made when an entry of the tree cannot be read")


def _put_refused_naming(monkeypatch: pytest.MonkeyPatch, tree: Path, entry: Path, cause: OSError) -> None:
    result = run_cli(monkeypatch, _refuse_put, ["jq-library", "put", "--dir", str(tree)])
    assert result.exit_code == 2, result.output
    assert f"cannot read '{entry}': {cause}" in visible(result.output)


def _stat_refusing(monkeypatch: pytest.MonkeyPatch, refused: Path) -> PermissionError:
    """Make ``os.stat`` refuse ``refused`` as it refuses an entry behind a folder the user cannot search."""
    stat = os.stat
    denied = PermissionError(13, "Permission denied", str(refused))

    def stat_refusing_the_entry(path, *args, **kwargs):
        if Path(path) == refused:
            raise denied
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat_refusing_the_entry)
    return denied


def test_put_refuses_a_jq_file_in_a_folder_it_may_list_but_not_search(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    tree = _tree(tmp_path / "lib", {"words.jq": "def shout: 1;\n", "text/trim.jq": "def trim_both: 2;\n"})
    entry = tree / "text" / "trim.jq"
    denied = _stat_refusing(monkeypatch, entry)

    _put_refused_naming(monkeypatch, tree, entry, denied)


def test_put_refuses_a_jq_link_into_a_folder_it_cannot_search(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    tree = _tree(tmp_path / "lib", {"words.jq": "def shout: 1;\n"})
    _tree(tmp_path / "locked", {"trim.jq": "def trim_both: 2;\n"})
    entry = tree / "trim.jq"
    entry.symlink_to(tmp_path / "locked" / "trim.jq")
    denied = _stat_refusing(monkeypatch, entry)

    _put_refused_naming(monkeypatch, tree, entry, denied)


def test_put_refuses_a_jq_link_that_loops(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    tree = _tree(tmp_path / "lib", {"words.jq": "def shout: 1;\n"})
    entry = tree / "loop.jq"
    entry.symlink_to(entry)

    _put_refused_naming(monkeypatch, tree, entry, OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(entry)))


def test_put_refuses_a_jq_link_to_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    tree = _tree(tmp_path / "lib", {"words.jq": "def shout: 1;\n"})
    entry = tree / "gone.jq"
    entry.symlink_to(tmp_path / "nowhere.jq")

    _put_refused_naming(
        monkeypatch, tree, entry, FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(entry))
    )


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
