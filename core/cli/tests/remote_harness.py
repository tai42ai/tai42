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
from collections.abc import Callable, Iterable
from typing import Any

import httpx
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
    line's dash runs so an empty cell keeps every later column in place."""
    header, separator, first, *_ = output.splitlines()
    spans = {header[m.start() : m.end()].strip(): m.span() for m in re.finditer(r"-+", separator)}
    start, end = spans[column]
    return first[start:end].strip()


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

    def _client(self: AppContext, *, anonymous: bool = False) -> ApiClient:
        return ApiClient(self.server_url, None if anonymous else self.api_key, transport=transport)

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
