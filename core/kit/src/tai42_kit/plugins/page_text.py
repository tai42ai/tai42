"""A docs page as its reader gets it: what the renderer runs or links, apart from what it shows as code.

:func:`read_page` blanks the code of a page and finds every address its links and images name. It
hides only what the renderer surely shows as code: where other marks may take a backtick for their
own (an address, a label, a formula), the rest of that run of text is read as live.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import defaultdict, deque
from dataclasses import dataclass

from tai42_kit.plugins.page_blocks import TextRun, line_ranges, read_blocks
from tai42_kit.plugins.page_links import LinkText, decoded

_MARK = re.compile(r"\\[!-/:-@\[-`{-~]|`+|\$+|\]?\[|\]\(|https?://|www\.", re.IGNORECASE)
_LABEL_REST = re.compile(r"(?:\\[\[\]\\]|[^\[\]])*+\]")
_ADDRESS_END = re.compile(r"[\s<]|\Z")
_VISIBLE = re.compile(r"[^\r\n]")
_CARRIAGE_RETURN = re.compile(r"\r(\n?)")


@dataclass(frozen=True)
class Reference:
    """One address a link or image of the page names, and where it stands."""

    target: str
    offset: int


@dataclass(frozen=True)
class Page:
    """A page's live text, as long as the page and with its lines, and every address it links to."""

    live: str
    references: list[Reference]
    untagged: frozenset[int]
    """Where each ``<`` stands that surely opens no tag: it is escaped, or opens a link's destination."""
    line_starts: list[int]

    def line_at(self, offset: int) -> int:
        """The number of the line ``offset`` stands on, from 1."""
        return bisect_right(self.line_starts, offset)


def read_page(text: str, start: int) -> Page:
    """Read ``text`` from ``start`` on, where its front matter ends; the front matter is blanked too."""
    blocks = read_blocks(text, start)
    code = [(0, start), *blocks.code]
    references: list[Reference] = []
    untagged: list[int] = []
    for run in blocks.runs:
        reader = _RunReader(run)
        code += reader.code
        references += reader.references
        untagged += reader.untagged
    parts: list[str] = []
    at = 0
    for first, last in sorted(code):
        parts += [text[at:first], _VISIBLE.sub(" ", text[first:last])]
        at = last
    parts.append(text[at:])
    live = _CARRIAGE_RETURN.sub(lambda end: " \n" if end.group(1) else "\n", "".join(parts))
    return Page(live, references, frozenset(untagged), [first for first, _ in line_ranges(text)])


class _Marks:
    """Where the runs of one repeated character stand in a text, to pair each with the next one as long."""

    def __init__(self, text: str, char: str) -> None:
        self._later: defaultdict[int, deque[tuple[int, int]]] = defaultdict(deque)
        for run in re.finditer(re.escape(char) + "+", text):
            self._later[run.end() - run.start()].append(run.span())

    def closing(self, start: int, end: int) -> int | None:
        """Where the span the run ``start:end`` opens closes; asked with a rising ``start``."""
        later = self._later[end - start]
        while later and later[0][0] < end:
            later.popleft()
        return later[0][1] if later else None


class _RunReader:
    """Reads one run of text from its first mark to its last."""

    def __init__(self, run: TextRun) -> None:
        self._run = run
        self._text = run.text
        self._links = LinkText(run.text)
        self.code: list[tuple[int, int]] = []
        self.references: list[Reference] = []
        self.untagged: list[int] = []
        # The labels surely open here, each with whether it is an image's.
        self._open: list[bool] = []
        # Where the marks end that may take what stands among them for their own.
        self._claimed_end = 0
        # Whether a pair of backticks here is surely a code span.
        self._certain = True
        self._address_end = -1
        self._backticks = [tick.start() for tick in re.finditer("`+", self._text)]
        start = 0
        if run.may_define:
            defined, start = self._links.definitions()
            for destination, at in defined:
                self._refer(destination, at)
                self._untag(at)
        self._read(start)

    def _refer(self, destination: str, at: int) -> None:
        self.references.append(Reference(decoded(destination), self._run.page_offset(at)))

    def _untag(self, at: int) -> None:
        if self._text.startswith("<", at):
            self.untagged.append(self._run.page_offset(at))

    def _claims(self, start: int, end: int) -> None:
        """Note that the marks ``start:end`` may take the backticks and brackets among them for their own."""
        self._claimed_end = max(self._claimed_end, end)
        after = bisect_right(self._backticks, start)
        if after < len(self._backticks) and self._backticks[after] < end:
            self._certain = False

    def _read(self, at: int) -> None:
        ticks, dollars = _Marks(self._text, "`"), _Marks(self._text, "$")
        bracketed = False
        while (mark := _MARK.search(self._text, at)) is not None:
            before = at
            start, at = mark.span()
            found = mark.group(0)
            if self._text.find("]", before, start) >= 0:
                self._open.clear()
            if found[0] == "`":
                at = self._read_code(start, at, ticks.closing(start, at))
            elif found[0] == "$":
                self._claims(start, dollars.closing(start, at) or start)
            elif found in ("[", "]["):
                bracketed = True
                self._open_label(start, at, image=start > before and self._text[start - 1] == "!")
            elif found == "](" and bracketed:
                at = self._read_resource(start, at)
            elif found == "\\<" and start >= self._claimed_end:
                self._untag(at - 1)
            elif found[0] not in "\\]":
                self._read_address(start, at)

    def _read_code(self, start: int, at: int, close: int | None) -> int:
        """Read the backticks ``start:at``, their pair ending at ``close``; return where to read on."""
        if close is None:
            return at
        if not self._certain:
            self._claims(start, len(self._text))
            return at
        self.code += self._run.page_ranges(start, close)
        return close

    def _open_label(self, start: int, at: int, *, image: bool) -> None:
        """Read the mark ``start:at`` that ends in an opening bracket."""
        mark = self._text[start:at]
        if mark == "][" or self._text.startswith("^", at):
            label = _LABEL_REST.match(self._text, at)
            self._claims(start, start if label is None else label.end())
            self._open.clear()
        elif start < self._claimed_end:
            self._open.clear()
        else:
            self._open.append(image)

    def _read_address(self, start: int, at: int) -> None:
        if self._address_end < at:
            end = _ADDRESS_END.search(self._text, at)
            self._address_end = len(self._text) if end is None else end.start()
        self._claims(start, self._address_end)

    def _read_resource(self, start: int, at: int) -> int:
        """Read what may be a link's destination after the ``](`` at ``start``; return where to read on."""
        link = self._links.resource(at)
        if link is None:
            self._open.clear()
            return at
        destination, opening, end = link
        self._refer(destination, at)
        if not self._open or start < self._claimed_end:
            self._open.clear()
            self._claims(start, end)
            return at
        if not self._open.pop():
            # A link holds no other link, so the labels around this one open none.
            self._open.clear()
        self._untag(opening)
        return end
