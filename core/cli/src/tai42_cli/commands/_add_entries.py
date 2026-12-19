"""Read the entries of an ``add``-file, the ``--file`` of the commands that add config entries."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer

from tai42_cli.commands._common import read_text_file


def read_add_entries(file: Path) -> list[Any]:
    """Read an ``add``-file's entries: one entry object, a bare JSON array, or an object with an ``"entries"`` list.

    An object is a single entry unless it has an ``"entries"`` key, whose value must then be a list.
    """
    try:
        parsed = json.loads(read_text_file(file, param_hint="--file"))
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"file must be valid JSON: {exc}", param_hint="--file") from exc
    if isinstance(parsed, dict):
        if "entries" not in parsed:
            return [parsed]
        entries = parsed["entries"]
        if isinstance(entries, list):
            return entries
        # an "entries" key that is not a list is a malformed wrapper, not a single entry
    if isinstance(parsed, list):
        return parsed
    raise typer.BadParameter(
        "file must be one entry object, a JSON array of entries, or an object with an 'entries' list",
        param_hint="--file",
    )
