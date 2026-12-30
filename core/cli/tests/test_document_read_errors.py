"""Every door that reads a user file or piped document answers a bad input as a usage error naming its option."""

from __future__ import annotations

import errno
import os
from pathlib import Path

import httpx
import pytest

from .remote_harness import run_cli, visible

_NOT_UTF8 = b'{"k": "caf\xe9"}'

_APPLY_TEMPLATE_JQ = [
    "states",
    "template-jq",
    "apply",
    "status",
    "--target-kind",
    "agent",
    "--target-name",
    "relay",
    "--kind",
    "person",
    "--key",
    "alice",
    "outcome",
]

_FILE_DOORS: list[tuple[list[str], str, str]] = [
    (["states", "put", "status", "--file"], "", "--file"),
    (["state-templates", "put", "status", "--file"], "", "--file"),
    ([*_APPLY_TEMPLATE_JQ, "--input"], "@", "--input"),
    (["hooks", "register", "--params-file"], "", "--params-file"),
    (["config", "env", "set", "--env-file"], "", "--env-file"),
    (["config", "profile", "set", "staging", "--env-file"], "", "--env-file"),
    (["manifest", "replace", "--file"], "", "--file"),
    (["manifest", "tools-add", "--file"], "", "--file"),
    (["manifest", "agents-add", "--file"], "", "--file"),
    (["mcp", "set", "--file"], "", "--file"),
    (["mcp", "add", "--file"], "", "--file"),
    (["templates", "upload", "prompts/greeting.md", "--file"], "", "--file"),
    (["backup", "import", "--section", "access_control"], "", "FILE"),
    (["variables", "set", "REPORT_TOKEN", "--value-file"], "", "--value-file"),
]

_PATH = "<path>"

_PATH_DOORS: list[tuple[list[str], str]] = [
    *(([*args, f"{prefix}{_PATH}"], option) for args, prefix, option in _FILE_DOORS),
    (["state-templates", "put", "status", "--data", "{}", "--jq", _PATH], "--jq"),
    (["jq-library", "put", "--dir", _PATH], "--dir"),
    (["session", "input", "s-1", "look", "--attach", _PATH], "--attach"),
    (["session", "files", "put", "s-1", _PATH, "notes"], "LOCAL"),
]

_STDIN_DOORS: list[tuple[list[str], str]] = [
    (["states", "put", "status"], "stdin"),
    (["hooks", "register", "--params-file", "-"], "--params-file"),
    (["config", "env", "set", "--stdin"], "--stdin"),
    (["config", "profile", "set", "staging", "--stdin"], "--stdin"),
    (["variables", "set", "REPORT_TOKEN", "-"], "-"),
]


def _no_request(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"a refused input sent {request.method} {request.url}")


def _assert_usage_error(result, option: str, words: str) -> None:
    output = visible(result.output)
    assert result.exit_code == 2, (result.exception, output)
    assert option in output
    assert words in output


@pytest.mark.parametrize(("args", "prefix", "option"), _FILE_DOORS)
def test_a_file_that_is_not_utf8_is_a_usage_error_naming_its_option(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, args: list[str], prefix: str, option: str
) -> None:
    (tmp_path / "doc").write_bytes(_NOT_UTF8)

    result = run_cli(monkeypatch, _no_request, [*args, f"{prefix}{tmp_path / 'doc'}"])

    _assert_usage_error(result, option, "not UTF-8 text")


@pytest.mark.parametrize(("args", "option"), _STDIN_DOORS)
def test_piped_bytes_that_are_not_utf8_are_a_usage_error_naming_their_option(
    monkeypatch: pytest.MonkeyPatch, args: list[str], option: str
) -> None:
    result = run_cli(monkeypatch, _no_request, args, stdin=_NOT_UTF8)

    _assert_usage_error(result, option, "not UTF-8 text")


@pytest.mark.parametrize(
    ("args", "option"),
    [
        (["states", "put", "status", "--file", "/no/such.json"], "--file"),
        (["state-templates", "put", "status", "--file", "/no/such.json"], "--file"),
        ([*_APPLY_TEMPLATE_JQ, "--input", "@/no/such.json"], "--input"),
    ],
)
def test_a_missing_file_is_a_usage_error_naming_its_option(
    monkeypatch: pytest.MonkeyPatch, args: list[str], option: str
) -> None:
    result = run_cli(monkeypatch, _no_request, args)

    _assert_usage_error(result, option, "cannot read '/no/such.json'")


@pytest.mark.parametrize(("args", "option"), _PATH_DOORS)
def test_a_path_that_cannot_be_reached_is_a_usage_error_naming_the_real_cause(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, args: list[str], option: str
) -> None:
    looped = tmp_path / "looped"
    looped.symlink_to(looped)

    result = run_cli(monkeypatch, _no_request, [arg.replace(_PATH, str(looped)) for arg in args])

    _assert_usage_error(result, option, f"cannot read '{looped}': [Errno {errno.ELOOP}] {os.strerror(errno.ELOOP)}")
    assert "does not exist" not in visible(result.output)
