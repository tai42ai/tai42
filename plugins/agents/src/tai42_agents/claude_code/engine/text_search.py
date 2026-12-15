"""The search for known texts in a file's bytes: as written, or inside a JSON string at any depth of quoting.

It owns the JSON escape alphabet. A line that reads as JSON is searched along its escapes, so a text is replaced in
whole escapes; every other stretch of the file is searched as it is. A text inside a JSON string leaves its line
reading; one standing in the line's own structure, outside a string, is replaced bare and the line no longer reads.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection
from typing import Final

_SHORT_ESCAPES: Final = {'"': '"', "\\": "\\", "/": "/", "\b": "b", "\f": "f", "\n": "n", "\r": "r", "\t": "t"}
#: The escape of a UTF-16 code unit, its four hex digits in the braces.
_CODE_ESCAPE: Final = "u{}"
_CODE_DIGITS: Final = "[0-9A-Fa-f]{4}"
#: What every JSON writer escapes inside a string.
_ALWAYS_ESCAPED: Final = frozenset('"\\' + "".join(map(chr, range(0x20))))
#: One escape of a JSON string.
_ESCAPE: Final = rb"\\(?:%s|.)" % _CODE_ESCAPE.format(_CODE_DIGITS).encode()
#: At any depth of quoting: each one adds backslashes.
_ESCAPE_AT_ANY_DEPTH: Final = re.compile(
    rf"\\+([{re.escape(''.join(_SHORT_ESCAPES.values()))}]|{_CODE_ESCAPE.format(_CODE_DIGITS)})"
)
_NOWHERE: Final = rb"(?!)"


class TextSearch:
    """One search for each of the texts, the longest first, so a text that holds another is replaced whole."""

    def __init__(self, texts: Collection[str]) -> None:
        """Compile the search for the texts; an empty one is none."""
        ordered = sorted({text for text in texts if text}, key=len, reverse=True)
        self._as_is = re.compile(b"|".join(_text_pattern(text, in_json=False) for text in ordered) or _NOWHERE)
        # An escape is passed whole, so a text is found only where one of the line's characters starts.
        in_json = b"|".join(_text_pattern(text, in_json=True) for text in ordered) or _NOWHERE
        self._in_json = re.compile(rb"(%s)|%s" % (in_json, _ESCAPE), re.DOTALL)

    def replace(self, content: bytes, marker: bytes) -> bytes:
        """The content with each text replaced by the marker.

        The search as it is finds where a text may stand; a line holding one that reads as JSON is then searched
        along its escapes instead.
        """
        parts: list[bytes] = []
        done = line_start = line_end = 0
        line_reads = False
        for found in self._as_is.finditer(content):
            if found.start() < done:
                continue
            # A line's bounds, and whether it reads as JSON, are decided at its first candidate.
            if found.start() >= line_end:
                line_start = content.rfind(b"\n", 0, found.start()) + 1
                line_end = content.find(b"\n", found.start()) + 1 or len(content)
                line_reads = line_start >= done and _reads_as_json(content[line_start:line_end])
            if line_reads and b"\n" not in found[0]:
                line = self._in_json.sub(lambda part: marker if part[1] else part[0], content[line_start:line_end])
                parts += (content[done:line_start], line)
                done = line_end
            else:
                parts += (content[done : found.start()], marker)
                done = found.end()
        return b"".join((*parts, content[done:]))


def undo_json_escapes(text: str) -> str:
    """The text with each JSON escape, at any depth of quoting, read as the character it stands for."""
    return _ESCAPE_AT_ANY_DEPTH.sub(lambda escape: json.loads(f'"\\{escape[1]}"'), text)


def _reads_as_json(line: bytes) -> bool:
    # A line that is no UTF-8, or nested past the parser's depth, does not read as JSON: the search takes it as it is.
    try:
        json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        return False
    return True


def _text_pattern(text: str, *, in_json: bool) -> bytes:
    # The last backslashes are only looked ahead for: their run may go on into the escape of what follows.
    body = text.rstrip("\\") or text
    rest = b"".join(_character(character, in_json=in_json) for character in body[1:])
    rest += rb"(?=\\)" if body != text else b""
    # Each branch starts with the byte it takes first, so the search skips to where one may start.
    pattern = b"|".join(form + rest for form in _forms(body[0], in_json=in_json, first=True))
    if in_json and any(character in _ALWAYS_ESCAPED for character in text) and (written := _written_pattern(text)):
        pattern += b"|" + written
    return pattern


def _written_pattern(text: str) -> bytes | None:
    """The text's bytes in a JSON line; quotes at either end and backslashes at its end are only looked for.

    There a quote may be the string's own, and a backslash the start of an escape; a text of those and spaces
    alone is not searched for as written.
    """
    tail = text[len(text.rstrip('"\\')) :]
    core = text[: len(text) - len(tail)]
    head = core[: len(core) - len(core.lstrip('"'))]
    core = core[len(head) :]
    if not core.strip(' "\\'):
        return None
    pattern = re.escape(core.encode())
    if head:
        pattern = rb"(?<=%s)" % re.escape(head.encode()) + pattern
    if tail:
        pattern += rb"(?=%s)" % re.escape(tail.encode())
    return pattern


def _character(character: str, *, in_json: bool) -> bytes:
    return rb"(?:%s)" % b"|".join(_forms(character, in_json=in_json, first=False))


def _forms(character: str, *, in_json: bool, first: bool) -> list[bytes]:
    """The character raw, unless a JSON line holds it and a JSON string always escapes it, or under its escapes.

    Each quoting adds backslashes to an escape: a quote's run stays odd, a backslash's even. At a text's start the
    run is entered at its first backslash alone and taken whole, so every backslash before the escape goes with the
    text, those of the text before it too, whatever depth of quoting their count gives; entered at each, a long run
    takes time that grows with its square.
    """
    run = rb"\\(?<!\\\\)" if first else rb"\\"
    units = character.encode("utf-16-be")
    code = rb"\\+".join(
        _CODE_ESCAPE.format(f"(?i:{units[at : at + 2].hex()})").encode() for at in range(0, len(units), 2)
    )
    forms = [run + rb"\\*" + code]
    short = _SHORT_ESCAPES.get(character)
    if short == '"':
        forms.append(run + rb'(?:\\\\)*"')
    elif short == "\\":
        forms.append(run + rb"\\(?:\\\\)*")
    elif short is not None:
        forms.append(run + rb"\\*" + short.encode())
    if not (in_json and character in _ALWAYS_ESCAPED):
        forms.append(re.escape(character.encode()))
    return forms
