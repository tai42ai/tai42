"""Shared harness for the remote command-group tests.

Every remote command talks to the ``/api/*`` surface through the shared
:class:`ApiClient`. These helpers stand a FAKE server up behind an httpx
``MockTransport`` — no real network — and invoke the compiled ``tai`` app with the
client pointed at it, so a command's request shaping, envelope handling, and typed
errors are all exercised against controlled responses.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Iterable
from typing import Any

import httpx
import pytest
from click.testing import CliRunner, Result

from tai42_cli import app as app_module
from tai42_cli.client import ApiClient
from tai42_cli.context import AppContext

Handler = Callable[[httpx.Request], httpx.Response]

#: Bodies a download spoils when it decodes them, strips their escapes or ends them with a line break.
DOWNLOAD_BODIES = {
    "not UTF-8": b"\x89PNG\r\n\x1a\n\x00\xff\xfe\n",
    "an ANSI sequence": b"a \x1b[31mred\x1b[0m\n\x07end\n",
    "no final line break": b"one\ntwo",
}

# CSI sequences (colour/style) Click's rich formatter emits when the runner
# forces colour; stripping them lets content assertions read the visible text.
_ANSI_CSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def strip_ansi(text: str) -> str:
    """Drop ANSI escape sequences so an assertion sees the plain visible text."""
    return _ANSI_CSI.sub("", text)


# Box-drawing glyphs rich frames an error panel with. rich picks the panel width
# from a console whose size can be fixed before any test env is applied, so a
# message token can wrap mid-phrase at whatever width that console detected.
_BOX_CHARS = re.compile(r"[│┃╭╮╰╯─━┌┐└┘├┤┬┴┼|]")


def visible(text: str) -> str:
    """The panel's text content, de-framed and de-wrapped — ANSI and box glyphs
    dropped, whitespace collapsed — so a substring assert reads the message
    regardless of the width rich rendered it at."""
    return " ".join(_BOX_CHARS.sub(" ", strip_ansi(text)).split())


def table_cell(output: str, column: str) -> str:
    """The cell of ``column`` in a rendered table's first record, read by the separator
    line's dash runs so an empty cell keeps every later column in place. The last column runs
    to the line's end."""
    header, separator, first, *_ = output.splitlines()
    spans = {header[m.start() : m.end()].strip(): m.span() for m in re.finditer(r"-+", separator)}
    start, end = spans[column]
    return first[start : None if end == len(separator) else end].strip()


def field_table(output: str) -> dict[str, str]:
    """The field/value table as a mapping."""
    _header, _separator, *rows = output.splitlines()
    return {field: value.strip() for field, _, value in (row.partition(" ") for row in rows)}


def data_response(payload: Any, status_code: int = 200) -> httpx.Response:
    """A ``{"data": ...}`` success envelope response."""
    return httpx.Response(status_code, json={"data": payload})


def error_response(message: str, status_code: int) -> httpx.Response:
    """An ``{"error": ...}`` failure envelope response."""
    return httpx.Response(status_code, json={"error": message})


def sse_response(frames: Iterable[Any], *, content_type: str = "text/event-stream") -> httpx.Response:
    """An SSE response whose ``data:`` frames carry the JSON-encoded ``frames``."""
    body = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
    return httpx.Response(200, headers={"content-type": content_type}, content=body.encode())


def serve_through(monkeypatch, handler: Handler) -> None:
    """Point every client the ``tai`` app opens at a fake server built from ``handler``."""
    transport = httpx.MockTransport(handler)

    def _client(self: AppContext, *, anonymous: bool = False, server: str | None = None) -> ApiClient:
        return ApiClient(server or self.server_url, None if anonymous else self.api_key, transport=transport)

    monkeypatch.setattr(AppContext, "client", _client)
    monkeypatch.setenv("TAI_API_KEY", "test-key")
    monkeypatch.setenv("TAI_SERVER_URL", "http://testserver")


def run_cli(
    monkeypatch,
    handler: Handler,
    args: list[str],
    *,
    json_output: bool = False,
    stdin: str | bytes | None = None,
) -> Result:
    """Invoke the compiled ``tai`` app against a fake server built from ``handler``.

    The shared client is redirected onto an httpx ``MockTransport`` wrapping
    ``handler`` (which returns the canned response per request), so no request
    leaves the process. ``stdin`` feeds the command's standard input for the
    stdin-sourced flags.
    """
    serve_through(monkeypatch, handler)
    full_args = (["--json"] if json_output else []) + args
    return CliRunner().invoke(app_module.app, full_args, input=stdin)


def printed_examples(monkeypatch: pytest.MonkeyPatch, *command: str) -> list[list[str]]:
    """The arguments a POSIX shell hands ``tai`` for each example of ``command``'s help, copied with all its lines and
    the same off a terminal of every width."""
    narrow, *wider = [_copied_examples(monkeypatch, command, columns) for columns in (80, 100, 200)]
    for copied in wider:
        assert copied == narrow
    return [_shell_arguments(example) for example in narrow]


def _copied_examples(monkeypatch: pytest.MonkeyPatch, command: Iterable[str], columns: int) -> list[str]:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - --help exits before any call
        raise AssertionError("--help must not reach the server")

    monkeypatch.setenv("COLUMNS", str(columns))
    result = run_cli(monkeypatch, handler, [*command, "--help"])
    assert result.exit_code == 0, result.output
    # The help pads each line to the terminal's width.
    printed = "\n".join(line.strip() for line in strip_ansi(result.output).splitlines())
    return re.findall(r"Example:\s+``(tai .+?)``", printed, re.DOTALL)


def _shell_arguments(command: str) -> list[str]:
    # A placeholder such as ``<id>`` is a value to fill in, which a shell reads as a redirection.
    filled = re.sub(r"<[^<>]+>", "value", command)
    script = f"set -e\ntai() {{ printf '%s\\0' \"$@\"; }}\n{filled}\n"
    ran = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False)
    assert ran.returncode == 0, f"{command}\n{ran.stderr}"
    return ran.stdout.split("\0")[:-1]
