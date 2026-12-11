"""Mask jq string literals and comments so a text scan never reads quoted text or a comment as code."""

import re
from typing import NamedTuple

from tai42_kit.utils.data.jq_reads.tokens import scan_string_literal

# A jq string literal masked to a NUL-delimited index token so quoted text
# (which may contain `as $name`, `.a.b`, digits) cannot false-trigger
# a scan; the index recovers the original literal.
JQ_STRING_TOKEN_RE = re.compile(r"\x00S(\d+)\x00")

# The plain code between literals and comments: copied in one jump.
_CODE_RE = re.compile(r'[^"#]+')


class MaskedJq(NamedTuple):
    """A jq program with its string literals masked and its comments dropped (:func:`mask_jq_string_literals`)."""

    text: str
    """The masked program: each string literal a ``\\x00S<idx>\\x00`` token, each comment removed."""
    literals: tuple[str, ...]
    """The original string literals (quotes included), indexed by their token."""


def mask_jq_string_literals(text: str) -> MaskedJq:
    r"""Replace each jq string literal with a `\\x00S<idx>\\x00` token.

    Returns the masked text and the original literals (including quotes). A
    string ends at the first unescaped `"` that is not inside `\\(...)`
    interpolation: interpolation is consumed as part of the string token, with
    its nested string literals (which may nest interpolation recursively) and
    their parens tracked so an inner `"` never reads as the outer terminator.
    An unescaped `#` outside a string opens a jq line comment; text to the next
    newline is dropped so text inside a comment is never scanned.
    Strings are matched before `#`, so a `#` inside a string is content, not a
    comment. A literal's end is found by :func:`~tai42_kit.utils.data.jq_reads.syntax.scan_string_literal`
    read leniently, so an unterminated literal is masked to the end of the text.
    Masking only removes text — it never introduces a false positive.
    """
    n = len(text)
    out: list[str] = []
    literals: list[str] = []
    i = 0
    while i < n:
        if (code := _CODE_RE.match(text, i)) is not None:
            out.append(code.group())
            i = code.end()
        elif text[i] == '"':
            end, _ = scan_string_literal(text, i, lenient=True)
            literals.append(text[i:end])
            out.append(f"\x00S{len(literals) - 1}\x00")
            i = end
        else:
            newline = text.find("\n", i + 1)
            i = n if newline < 0 else newline
    return MaskedJq("".join(out), tuple(literals))
