"""Output rendering for the ``tai`` CLI.

Human-readable tables by default; raw JSON under the global ``--json`` flag for
scripting and piping. All human-readable output of this package, on stdout and stderr,
is written by :func:`write_text`, which treats it as untrusted: control characters (which include
terminal escape sequences) are stripped as it is written, so a malicious tool/resource
name cannot inject cursor moves or colour codes. The raw JSON and a file's body are
printed exact, never stripped. A table cell first reads each whitespace run
(line breaks and tabs included) as one space, so a multi-line value stays on its row
with its words apart.
"""

import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import IO, Any

import typer

# Categories covering C0/C1 control characters (Cc — includes ESC, the start of
# every ANSI terminal escape) and zero-width/format characters (Cf).
_STRIP_CATEGORIES = {"Cc", "Cf"}

_WHITESPACE_RUN = re.compile(r"\s+")


def strip_control(text: str) -> str:
    """Drop control and format characters from an untrusted text, all but its line breaks and tabs."""
    return "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch) not in _STRIP_CATEGORIES)


def write_text(text: str, *, err: bool = False, nl: bool = True, file: IO[str] | None = None) -> None:
    """Write human-readable ``text``, stripped of control characters, and flush it.

    It goes to ``file`` where one is given, else to stderr under ``err``, else to stdout; ``nl`` ends it with a
    line break.
    """
    typer.echo(strip_control(text), file=file, nl=nl, err=err)  # noqa: TID251 - the one writer the rule sends every other to


def write_exact(body: bytes) -> None:
    """Write ``body`` to stdout byte for byte: nothing stripped, no line break added."""
    typer.echo(body, nl=False)  # noqa: TID251 - a file's bytes, which stripping would change


def one_line(text: str) -> str:
    """``text`` with each whitespace run, line breaks and tabs included, read as one space."""
    return _WHITESPACE_RUN.sub(" ", text)


def _cell(value: Any) -> str:
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, default=str, ensure_ascii=False)
    return strip_control(one_line(text))


def render_json(data: Any) -> str:
    """Pretty-printed JSON for machine/pipe consumption.

    ``json.dumps`` escapes the C0 control characters (``0x00``-``0x1F``, including
    the ESC that arms an ANSI sequence) inside string values, but NOT the C1 range
    (``0x80``-``0x9F``); the payload is left byte-faithful for downstream tools
    rather than stripped, so this output is for a pipe, not a raw terminal.
    """
    return json.dumps(data, indent=2, default=str, ensure_ascii=False)


# A cell up to this many characters, a terminal line, aligns its column; a longer one runs past it and the rest of its
# row follows it.
_ALIGNED_CELL_WIDTH = 80


def render_table(records: Sequence[Mapping[str, Any]], columns: Sequence[str]) -> str:
    """A column-aligned table of ``records`` restricted to ``columns``, each line ending where its text ends.

    The last column is as wide as its heading, every other as wide as its heading and its cells of at most
    80 characters. A longer cell is printed whole, past its column, and the rest of its row follows it.
    """
    headers = [strip_control(column) for column in columns]
    rows = [[_cell(record.get(column)) for column in columns] for record in records]

    # Nothing stands to the right of the last column, so no cell widens it.
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row[:-1]):
            if len(cell) <= _ALIGNED_CELL_WIDTH:
                widths[index] = max(widths[index], len(cell))

    lines = [
        "  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True)).rstrip()
        for line in [headers, ["-" * width for width in widths], *rows]
    ]
    return "\n".join(lines)


def print_json(data: Any, *, file: IO[str] | None = None) -> None:
    """Print ``data`` as pretty JSON to ``file`` (stdout by default), and flush it."""
    typer.echo(render_json(data), file=file)  # noqa: TID251 - raw JSON for a pipe, which stripping would change


def print_records(
    records: Sequence[Mapping[str, Any]],
    columns: Sequence[str],
    *,
    json_output: bool,
    file: IO[str] | None = None,
) -> None:
    """Render a list of records as a table, or as raw JSON under ``--json``."""
    if json_output:
        print_json(list(records), file=file)
    else:
        write_text(render_table(records, columns), file=file)


def print_result(data: Any, *, json_output: bool, file: IO[str] | None = None) -> None:
    """Render a single result.

    Under ``--json`` the raw value is emitted; the human form is a two-column
    key/value table for a mapping, a text as it stands, else the value on one line.
    """
    if json_output:
        print_json(data, file=file)
    elif isinstance(data, Mapping):
        rows = [{"field": str(key), "value": value} for key, value in data.items()]
        write_text(render_table(rows, ["field", "value"]), file=file)
    elif isinstance(data, str):
        write_text(data, file=file)
    else:
        write_text(_cell(data), file=file)
