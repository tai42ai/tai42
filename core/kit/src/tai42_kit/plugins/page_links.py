"""The links of a docs page's text, as the docs site's renderer reads them.

A link or image names its destination in parentheses after its text (``[text](destination "title")``)
or in a definition of its own (``[label]: destination "title"``), either way bare or in angle brackets,
on the same line or the next, with characters written as backslash escapes or ``&name;`` references.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from html.entities import html5

_SPACE = re.compile(r"[ \t\n]*+")
_LINE_SPACE = re.compile(r"[ \t]*+")
_LABEL = re.compile(r"\[((?:\\[\[\]\\]|[^\[\]])++)\]:")
# The most characters a label holds, a footnote's too.
LABEL_LIMIT = 999
_ENCLOSED = re.compile(r"<((?:\\[<>\\]|[^<>\n])*+)>")
_TITLE_CLOSERS = {'"': '"', "'": "'", "(": ")"}
# A mark that may close a title, or an escaped one, which does not.
_TITLE_MARK = re.compile(r"""\\[\\"')]|["')]""")
_BARE_PART = re.compile(r"\\[()\\]|[^\x00-\x20\x7f()\\]++|[()\\]")
_NESTING_LIMIT = 32
_ENCODED = re.compile(r"\\([!-/:-@\[-`{-~])|&(?:#([0-9]{1,7})|#[xX]([0-9A-Fa-f]{1,6})|([0-9A-Za-z]{1,31}));", re.ASCII)


def decoded(destination: str) -> str:
    """The address ``destination`` stands for, its escapes and character references read."""

    def character(found: re.Match[str]) -> str:
        escaped, decimal, hexadecimal, name = found.groups()
        if escaped is not None:
            return escaped
        if name is not None:
            return html5.get(f"{name};", found.group(0))
        number = int(decimal) if decimal is not None else int(hexadecimal, 16)
        return chr(number) if number <= 0x10FFFF else "\ufffd"

    return _ENCODED.sub(character, destination)


def _destination(text: str, at: int, *, nesting: int | None) -> tuple[str, int] | None:
    """The destination written at ``at`` and where it ends, its parentheses ``nesting`` deep at most."""
    enclosed = _ENCLOSED.match(text, at)
    if enclosed is not None:
        return enclosed.group(1), enclosed.end()
    if text.startswith("<", at):
        return None
    depth = 0
    end = at
    for part in _BARE_PART.finditer(text, at):
        if part.start() != end:
            break
        if part.group(0) == "(":
            if depth == nesting:
                return None
            depth += 1
        elif part.group(0) == ")":
            if depth == 0:
                break
            depth -= 1
        end = part.end()
    return None if depth or end == at else (text[at:end], end)


def _space_end(pattern: re.Pattern[str], text: str, at: int) -> int:
    found = pattern.match(text, at)
    return at if found is None else found.end()


class LinkText:
    """The links that can be read in one run of ``text``.

    Where a title's closing mark stands is looked up, never searched for again: many links left open
    over one long text would each search it to its end.
    """

    def __init__(self, text: str) -> None:
        """Read links in ``text``."""
        self._text = text
        self._closers: dict[str, list[int]] = {}

    def _title_end(self, at: int) -> int | None:
        """Where a title set off from what stands before ``at`` ends."""
        start = _space_end(_SPACE, self._text, at)
        closer = _TITLE_CLOSERS.get(self._text[start : start + 1]) if start > at else None
        if closer is None:
            return None
        if closer not in self._closers:
            self._closers[closer] = [
                mark.start() for mark in _TITLE_MARK.finditer(self._text) if mark.group(0) == closer
            ]
        ends = self._closers[closer]
        after = bisect_right(ends, start)
        return ends[after] + 1 if after < len(ends) else None

    def resource(self, at: int) -> tuple[str, int, int] | None:
        """The destination in the parenthesis opened before ``at``, where it starts and where the parenthesis closed.

        ``None`` for prose.
        """
        text = self._text
        start = _space_end(_SPACE, text, at)
        if text.startswith(")", start):
            return "", start, start + 1
        found = _destination(text, start, nesting=_NESTING_LIMIT)
        if found is None:
            return None
        destination, end = found
        titled = self._title_end(end)
        close = _space_end(_SPACE, text, end if titled is None else titled)
        return (destination, start, close + 1) if text.startswith(")", close) else None

    def definitions(self) -> tuple[list[tuple[str, int]], int]:
        """The definitions a paragraph opens with, as destinations and their positions, and where the last ends."""
        text = self._text
        found: list[tuple[str, int]] = []
        end = 0
        at = _space_end(_SPACE, text, 0)
        while (label := _LABEL.match(text, at)) is not None:
            if len(label.group(1)) > LABEL_LIMIT or not label.group(1).strip(" \t\n"):
                break
            start = _space_end(_SPACE, text, label.end())
            destination = _destination(text, start, nesting=None)
            if destination is None:
                break
            titled = self._title_end(destination[1])
            line_end = None if titled is None else _line_end(text, titled)
            if line_end is None:
                line_end = _line_end(text, destination[1])
            if line_end is None:
                break
            found.append((destination[0], start))
            end = line_end
            at = _space_end(_SPACE, text, end)
        return found, end


def _line_end(text: str, at: int) -> int | None:
    end = _space_end(_LINE_SPACE, text, at)
    return end if end == len(text) or text[end] == "\n" else None
