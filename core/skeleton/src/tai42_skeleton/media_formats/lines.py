"""The one check of the form of a place's lines."""

from __future__ import annotations

from collections.abc import Iterable

from tai42_contract.media_formats import ConversionLine


class ConversionLinesRefusedError(ValueError):
    """A place's lines whose form is wrong; the text says what is wrong to whoever sets them."""


def check_lines(lines: Iterable[ConversionLine]) -> None:
    """Raise :class:`ConversionLinesRefusedError` where two of ``lines`` have one from-format.

    Whether a format is offered, a pair has a conversion or its tool is loaded is not asked: a place keeps its
    lines through a save and a restore whatever is declared.
    """
    seen: set[str] = set()
    for line in lines:
        if line.from_format in seen:
            raise ConversionLinesRefusedError(
                f"{line.from_format} is converted by two lines: a place has one line per from-format"
            )
        seen.add(line.from_format)


__all__ = ["ConversionLinesRefusedError", "check_lines"]
