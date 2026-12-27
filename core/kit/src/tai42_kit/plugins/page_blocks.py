"""The blocks of a docs page, as the docs site's renderer reads them.

The renderer reads CommonMark with GFM and math, less what MDX takes out: no indented code, no
raw HTML blocks, so a block may stand at any indent. :func:`read_blocks` walks the page line by
line through its quotes, list items and footnotes and returns each fenced code block's lines and
each run of text (a paragraph with its link definitions, a heading, a table cell). Its time grows
in line with the page: no line is walked more than a fixed number of times, whatever its nesting.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from functools import cached_property

from tai42_kit.plugins.page_links import LABEL_LIMIT, LinkText

_LINE_END = re.compile(r"\r\n|\r|\n")
_FENCE = re.compile(r"(`{3,})[^`]*\Z|(~{3,})")
_MATH = re.compile(r"(\${2,})[^$]*\Z")
_HEADING = re.compile(r"#{1,6}(?=[ \t]|\Z)")
_SETEXT = re.compile(r"(?:=+|-+)[ \t]*\Z")
_ORDERED = re.compile(r"([0-9]{1,9})([.)])")
_FOOTNOTE = re.compile(r"\[\^((?:\\[\[\]\\]|[^\s\[\]])++)\]:")
# A pipe between two cells, or an escaped one, which is none.
_PIPE = re.compile(r"\\[\\|]|\|")
_TABLE_RULE = re.compile(r"\|?[ \t]*+(?::?-++:?[ \t]*+(?:\|[ \t]*+|\Z))++\Z")
_DASHES = re.compile(r"-+")


@dataclass(frozen=True)
class TextRun:
    """One run of inline text: its lines joined by newlines, without the marks of the blocks around them."""

    text: str
    starts: tuple[int, ...]
    """Where each line starts in ``text``."""
    offsets: tuple[int, ...]
    """Where each line starts in the page."""
    may_define: bool = False
    """Whether link definitions may open the run (a paragraph)."""

    def page_offset(self, at: int) -> int:
        """Where position ``at`` of ``text`` stands in the page."""
        line = bisect_right(self.starts, at) - 1
        return self.offsets[line] + at - self.starts[line]

    def page_ranges(self, start: int, end: int) -> list[tuple[int, int]]:
        """The page ranges ``text[start:end]`` covers, one per line."""
        ranges: list[tuple[int, int]] = []
        line = bisect_right(self.starts, start) - 1
        while line < len(self.starts) and self.starts[line] < end:
            line_end = self.starts[line + 1] - 1 if line + 1 < len(self.starts) else len(self.text)
            first, last = max(start, self.starts[line]), min(end, line_end)
            ranges.append(
                (self.offsets[line] + first - self.starts[line], self.offsets[line] + last - self.starts[line])
            )
            line += 1
        return ranges


@dataclass
class Blocks:
    """The page ranges that are fenced code, and the runs of text, in page order."""

    code: list[tuple[int, int]] = field(default_factory=list)
    runs: list[TextRun] = field(default_factory=list)


def line_ranges(text: str, start: int = 0) -> list[tuple[int, int]]:
    """Each line of ``text`` from ``start`` on, as the range between its line ends."""
    ranges: list[tuple[int, int]] = []
    at = start
    for end in _LINE_END.finditer(text, start):
        ranges.append((at, end.start()))
        at = end.end()
    ranges.append((at, len(text)))
    return ranges


class _Line:
    """One line of the page and how far its containers' marks were read, in characters and in columns."""

    def __init__(self, text: str, start: int) -> None:
        self.text = text
        self.start = start
        self.at = 0
        self.column = 0
        # Columns still to read of a tab a container took only a part of.
        self.owed = 0
        self.last = len(text.rstrip(" \t"))

    @property
    def blank(self) -> bool:
        return self.at >= self.last

    @property
    def char(self) -> str:
        """The next character, a space while a tab is partly read."""
        return " " if self.owed else self.text[self.at : self.at + 1]

    def mark(self) -> tuple[int, int, int]:
        return self.at, self.column, self.owed

    def back_to(self, mark: tuple[int, int, int]) -> None:
        self.at, self.column, self.owed = mark

    def skip_space(self, limit: int | None = None) -> int:
        """Read whitespace, ``limit`` columns of it at most; return the columns read."""
        read = 0
        while limit is None or read < limit:
            if not self.owed:
                char = self.text[self.at : self.at + 1]
                if char not in (" ", "\t") or not char:
                    break
                self.at += 1
                self.owed = 4 - self.column % 4 if char == "\t" else 1
            step = self.owed if limit is None else min(self.owed, limit - read)
            self.owed -= step
            self.column += step
            read += step
        return read

    def take(self, count: int) -> None:
        self.at += count
        self.column += count

    @cached_property
    def _rule_starts(self) -> dict[str, int]:
        return {char: len(self.text.rstrip(f"{char} \t")) for char in "*-_"}

    def is_rule(self) -> bool:
        """Whether the rest of the line is a thematic break."""
        char = self.char
        if char not in ("*", "-", "_") or not char or self.at < self._rule_starts[char]:
            return False
        second = self.text.find(char, self.at + 1)
        return second > 0 and self.text.find(char, second + 1) > 0


@dataclass
class _Container:
    """An open quote (``>``), footnote (``^``) or list item (its marker)."""

    kind: str
    size: int = 0
    """The columns a later line of a list item is indented by."""
    blank: bool = False
    """A list item whose first line is empty."""
    ended: bool = False
    """That item, once a second empty line followed."""


class _Reader:
    def __init__(self) -> None:
        self.found = Blocks()
        self.stack: list[_Container] = []
        # Where the quotes stand in the stack: an empty line ends the first one and all inside it.
        self.quotes: list[int] = []
        # Where all but the footnotes stand.
        self.others: list[int] = []
        self.fence: tuple[str, int] | None = None
        self.paragraph: list[tuple[str, int]] = []
        self.in_table = False

    def read(self, line: _Line) -> None:
        """Take in the page's next line."""
        if line.blank:
            self._read_blank(line)
            return
        depth, restarted = self._continue_containers(line)
        inside = depth == len(self.stack)
        if inside and self.fence is not None:
            self._read_text(line, lazy=False)
            return
        interrupts = inside and not restarted and bool(self.paragraph)
        opened = self._open_container(line, interrupts=interrupts)
        if opened is None:
            self._read_text(line, lazy=not inside, depth=depth)
            return
        self._end_flow()
        self._leave(depth)
        while opened is not None:
            if opened.kind == ">":
                self.quotes.append(len(self.stack))
            if opened.kind != "^":
                self.others.append(len(self.stack))
            self.stack.append(opened)
            opened = self._open_container(line, interrupts=interrupts)
        self._read_text(line, lazy=False)

    def finish(self) -> Blocks:
        self._end_flow()
        return self.found

    # -- containers ----------------------------------------------------------------------

    def _read_blank(self, line: _Line) -> None:
        if self.quotes:
            self._end_flow()
            self._leave(self.quotes[0])
        elif self.stack and self.stack[-1].blank:
            self.stack[-1].ended = True
        if self.fence is None:
            self._end_flow()

    def _leave(self, depth: int) -> None:
        del self.stack[depth:]
        for places in (self.quotes, self.others):
            while places and places[-1] >= depth:
                places.pop()

    def _continue_containers(self, line: _Line) -> tuple[int, bool]:
        """How many open containers the line goes on in, and whether it starts the next item of the last one's list."""
        depth = 0
        while depth < len(self.stack):
            container = self.stack[depth]
            mark = line.mark()
            if container.kind == ">":
                line.skip_space()
                if line.char != ">":
                    line.back_to(mark)
                    return depth, False
                self._take_quote_mark(line)
                depth += 1
                continue
            if container.kind == "^":
                indent = line.skip_space(4)
                # The indent of a footnote counts for the footnotes that open right inside it too.
                shares_indent = indent == 0 and depth > 0 and self.stack[depth - 1].kind == "^"
                if indent < 4 and not shares_indent:
                    line.back_to(mark)
                    return depth, False
                depth += 1
                if shares_indent:
                    # So do all that follow it, one inside the other.
                    after = bisect_left(self.others, depth)
                    depth = self.others[after] if after < len(self.others) else len(self.stack)
                continue
            ended, container.ended, container.blank = container.ended, False, False
            if not ended and line.skip_space(container.size) == container.size:
                depth += 1
                continue
            line.back_to(mark)
            sibling = self._open_container(line, interrupts=False, item_of=container.kind)
            if sibling is None:
                return depth, False
            self._end_flow()
            self._leave(depth + 1)
            self.stack[depth] = sibling
            return depth + 1, True
        return len(self.stack), False

    @staticmethod
    def _take_quote_mark(line: _Line) -> None:
        line.take(1)
        line.skip_space(1)

    def _open_container(self, line: _Line, *, interrupts: bool, item_of: str | None = None) -> _Container | None:
        """Read the marks that open a container here, a list item of marker ``item_of`` alone when given."""
        mark = line.mark()
        indent = line.skip_space()
        opened = None if line.blank else self._container_at(line, indent, interrupts=interrupts, item_of=item_of)
        if opened is None:
            line.back_to(mark)
        return opened

    def _container_at(self, line: _Line, indent: int, *, interrupts: bool, item_of: str | None) -> _Container | None:
        char = line.char
        if item_of is None and char == ">":
            self._take_quote_mark(line)
            return _Container(">")
        if item_of is None and char == "[":
            label = _FOOTNOTE.match(line.text, line.at)
            if label is None or len(label.group(1)) > LABEL_LIMIT:
                return None
            line.take(label.end() - label.start())
            line.skip_space()
            return _Container("^")
        if char in ("*", "+", "-"):
            if line.is_rule():
                return None
            marker, width = char, 1
        else:
            ordered = _ORDERED.match(line.text, line.at)
            if ordered is None or (interrupts and ordered.group(1) != "1"):
                return None
            marker, width = ordered.group(2), ordered.end() - ordered.start()
        if item_of is not None and marker != item_of:
            return None
        line.take(width)
        if line.blank:
            return None if interrupts else _Container(marker, indent + width + 1, blank=True)
        space = line.skip_space()
        return _Container(marker, indent + width + space) if space else None

    # -- what stands in them -------------------------------------------------------------

    def _end_flow(self) -> None:
        self._end_paragraph()
        self.fence = None
        self.in_table = False

    def _end_paragraph(self) -> None:
        if self.paragraph:
            self._add_run(self.paragraph, may_define=True)
            self.paragraph = []

    def _add_run(self, lines: list[tuple[str, int]], *, may_define: bool = False) -> None:
        starts: list[int] = []
        at = 0
        for text, _ in lines:
            starts.append(at)
            at += len(text) + 1
        offsets = tuple(offset for _, offset in lines)
        self.found.runs.append(TextRun("\n".join(text for text, _ in lines), tuple(starts), offsets, may_define))

    def _read_text(self, line: _Line, *, lazy: bool, depth: int | None = None) -> None:
        """Read what stands in the containers; a ``lazy`` line, which goes on in ``depth`` of them, ends the others.

        It ends none when it goes on with a paragraph.
        """
        if self.fence is not None and not lazy:
            self._read_fenced(line, self.fence)
            return
        self.fence = None
        line.skip_space()
        rest, offset = line.text[line.at :], line.start + line.at
        if not rest.strip(" \t"):
            self._end_flow()
            return
        if not lazy and self._starts_table(rest):
            head, head_offset = self.paragraph.pop()
            self._end_paragraph()
            self._add_cells(head, head_offset)
            self.in_table = True
            return
        if self._read_block(line, rest, offset, lazy=lazy):
            goes_on = False
        elif self.in_table and not lazy:
            self._add_cells(rest, offset)
            return
        else:
            goes_on = bool(self.paragraph)
            self.in_table = False
            self.paragraph.append((rest, offset))
        if lazy and not goes_on and depth is not None:
            self._leave(depth)

    def _read_fenced(self, line: _Line, fence: tuple[str, int]) -> None:
        char, size = fence
        rest = line.text[line.at :].strip(" \t")
        closes = len(rest) >= size and not rest.strip(char)
        if char != "$":
            self.found.code.append((line.start + line.at, line.start + len(line.text)))
        elif not closes:
            self._add_run([(line.text[line.at :], line.start + line.at)])
        if closes:
            self.fence = None

    def _read_block(self, line: _Line, rest: str, offset: int, *, lazy: bool) -> bool:
        """Read a block that ends the paragraph before it; whether there was one."""
        fence = _FENCE.match(rest)
        math = _MATH.match(rest)
        underlines = bool(self.paragraph) and not lazy and _SETEXT.match(rest) is not None
        if fence is not None:
            self._end_flow()
            marks = fence.group(1) or fence.group(2)
            self.fence = (marks[0], len(marks))
            self.found.code.append((offset, offset + len(rest)))
        elif math is not None:
            self._end_flow()
            self.fence = ("$", len(math.group(1)))
            self._add_run([(rest, offset)])
        elif _HEADING.match(rest) is not None:
            self._end_flow()
            self._add_run([(rest, offset)])
        elif line.is_rule() or (underlines and not self._only_defines()):
            self._end_flow()
        elif underlines:
            # An underline has no heading to end under definitions alone: it opens a paragraph.
            self._end_flow()
            self.paragraph.append((rest, offset))
        else:
            return False
        return True

    def _only_defines(self) -> bool:
        text = "\n".join(text for text, _ in self.paragraph)
        return LinkText(text).definitions()[1] >= len(text)

    def _starts_table(self, rest: str) -> bool:
        """Whether ``rest`` is the rule under a table's head, the paragraph's last line."""
        if not self.paragraph or _TABLE_RULE.match(rest) is None or not ("|" in rest or ":" in rest):
            return False
        return len(_cells(self.paragraph[-1][0])) == len(_DASHES.findall(rest))

    def _add_cells(self, row: str, offset: int) -> None:
        for start, end in _cells(row):
            self._add_run([(row[start:end], offset + start)])


def _cells(row: str) -> list[tuple[int, int]]:
    """The ranges between the pipes of ``row``; one before a leading pipe or after a trailing one is no cell."""
    pipes = [mark.start() for mark in _PIPE.finditer(row) if mark.group(0) == "|"]
    cells = list(zip([0, *(pipe + 1 for pipe in pipes)], [*pipes, len(row)], strict=True))
    first = 1 if row.startswith("|") else 0
    last = len(cells) if row[cells[-1][0] :].strip(" \t") else len(cells) - 1
    return cells[first:last]


def read_blocks(text: str, start: int = 0) -> Blocks:
    """The fenced code and the runs of text of ``text`` from ``start`` on."""
    reader = _Reader()
    for first, last in line_ranges(text, start):
        reader.read(_Line(text[first:last], first))
    return reader.finish()
