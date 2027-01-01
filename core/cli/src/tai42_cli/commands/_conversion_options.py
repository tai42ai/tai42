"""The ``--convert`` option every command that sets a place's conversion lines takes."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated

import typer

_CONVERT_FORM = "FROM:TO"

ConvertOption = Annotated[
    list[str] | None,
    typer.Option(
        "--convert",
        metavar=_CONVERT_FORM,
        help="Convert the files of a format before they are handed on, as FROM:TO, "
        "e.g. application/pdf:text/plain (repeatable).",
    ),
]


def _conversion_line(value: str) -> dict[str, str]:
    from_format, _, to_format = value.partition(":")
    if not from_format or not to_format or ":" in to_format:
        raise typer.BadParameter(f"expected {_CONVERT_FORM}, got {value!r}", param_hint="--convert")
    return {"from_format": from_format, "to_format": to_format}


def conversion_lines(values: Sequence[str] | None) -> list[dict[str, str]]:
    """The lines the ``--convert`` values name, as a body carries them; empty where none is given."""
    return [_conversion_line(value) for value in values or ()]


__all__ = ["ConvertOption", "conversion_lines"]
