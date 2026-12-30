"""The lexer of the jq subset the read analysis reads: jq text into tokens.

A text outside the subset raises :class:`UnboundedProgramError` naming the first construct it cannot scan.
"""

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import chain, pairwise
from types import MappingProxyType
from typing import Final

from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError

__all__ = [
    "VARIABLE_RE",
    "Token",
    "literal_string",
    "scan_string_literal",
    "spell",
    "tokenize",
    "walk_tokens",
]

# A ``$name`` reference in jq text.
VARIABLE_RE: Final = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")

_KEYWORDS: Final = frozenset(
    {
        "def",
        "if",
        "then",
        "elif",
        "else",
        "end",
        "as",
        "reduce",
        "foreach",
        "try",
        "catch",
        "label",
        "import",
        "include",
        "and",
        "or",
        "__loc__",
    }
)
# Longest first, so a prefix never shadows a longer operator.
_OPERATORS: Final = (
    "?//",
    "//=",
    "|=",
    "+=",
    "-=",
    "*=",
    "/=",
    "%=",
    "==",
    "!=",
    "<=",
    ">=",
    "//",
    "::",
    "|",
    ",",
    "(",
    ")",
    "[",
    "]",
    "{",
    "}",
    ":",
    ";",
    "?",
    "=",
    "<",
    ">",
    "+",
    "-",
    "*",
    "/",
    "%",
)
_IDENT: Final = r"[A-Za-z_][A-Za-z0-9_]*"
_NUMBER: Final = r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
# One alternative per token form, tried in order: ``..`` before a number or a field, a number before ``.``, an
# operator alternation longest first. A string with no interpolation is matched whole; one with ``\(`` (or one left
# open) matches nothing here and is scanned by ``_string_token``.
_TOKEN_RE: Final = re.compile(
    rf"""
    (?P<blank>[ \t\r\n]+)
    | (?P<comment>\#[^\n]*)
    | (?P<str>"[^"\\]*(?:\\[^(][^"\\]*)*")
    | (?P<dotdot>\.\.)
    | (?P<num>{_NUMBER})
    | \.(?P<field>{_IDENT})
    | (?P<dot>\.)
    | \$(?P<var>{_IDENT})
    | @(?P<fmt>{_IDENT})
    | (?P<word>{_IDENT})
    | (?P<op>{"|".join(re.escape(op) for op in _OPERATORS)})
    """,
    re.VERBOSE,
)
_STRING_STOP_RE: Final = re.compile(r'["\\]')
_NESTING: Final = {"(": 1, ")": -1}
_INTERPOLATION_STOP_RE: Final = re.compile(r'["#()]')


@dataclass(frozen=True)
class Token:
    """One lexical token; a string token carries its literal segments and its tokenized interpolations.

    ``gap`` is the blank text between the token before it and it, as typed, the comments there taken out: the layout
    of the text the tokens came from, which two equal tokens may differ in.
    """

    kind: str  # "field" "dot" "dotdot" "ident" "kw" "var" "num" "str" "fmt" "op" "eof"
    text: str
    segments: tuple[str, ...] = ()  # a string's literal segments, around its interpolations
    interpolations: tuple[tuple["Token", ...], ...] = ()  # a string's ``\\(...)`` programs, tokenized
    gap: str = field(default="", compare=False)


def tokenize(text: str) -> list[Token]:
    """The tokens of ``text``, ending in an ``eof`` token."""
    return _scan(text, 0, in_interpolation=False)[0]


def _scan(text: str, i: int, *, in_interpolation: bool) -> tuple[list[Token], int]:
    r"""The tokens of ``text`` from ``i``, ending in an ``eof`` token, and the index just past them.

    ``in_interpolation`` reads one ``\(...)`` program, ``i`` just past its ``(``, up to the ``)`` that closes it; the
    ``eof`` token carries the gap before that ``)``.
    """
    tokens: list[Token] = []
    append = tokens.append
    match = _TOKEN_RE.match
    n = len(text)
    depth = 0
    gap = ""
    while i < n:
        m = match(text, i)
        if m is None:
            tok, i = _string_token(text, i, gap)
            append(tok)
            gap = ""
            continue
        kind = m.lastgroup
        i = m.end()
        if kind == "blank":
            gap += m.group()
            continue
        if kind == "comment":
            # jq ends a comment at the line feed, and joins the next line where a backslash that no other one escapes
            # stands before the line feed or before its carriage return.
            line = m.group().removesuffix("\r")
            if (len(line) - len(line.rstrip("\\"))) % 2:
                raise UnboundedProgramError("a comment continued onto the next line")
            if in_interpolation:
                raise UnboundedProgramError("a comment inside a string interpolation")
            continue
        tok = _matched_token(m, gap)
        gap = ""
        if in_interpolation and kind == "op":
            depth += _NESTING.get(tok.text, 0)
            if depth < 0:
                append(Token("eof", "", gap=tok.gap))
                return tokens, i
        append(tok)
    if in_interpolation:
        raise UnboundedProgramError("an unterminated string interpolation")
    append(Token("eof", "", gap=gap))
    return tokens, n


def _matched_token(m: re.Match[str], gap: str) -> Token:
    """The token of a ``_TOKEN_RE`` match that is neither a blank nor a comment, ``gap`` before it."""
    kind = m.lastgroup
    if kind == "word":
        word = m.group()
        return Token("kw" if word in _KEYWORDS else "ident", word, gap=gap)
    if kind == "str":
        literal = m.group()
        return Token("str", literal, (literal[1:-1],), gap=gap)
    return Token(kind, m.group(kind), gap=gap)  # type: ignore[arg-type]


_SIGILS: Final = {"field": ".", "var": "$", "fmt": "@"}
_NO_RENAMES: Final[Mapping[str, str]] = MappingProxyType({})


def spell(tokens: Sequence[Token], renames: Mapping[str, str] = _NO_RENAMES) -> str:
    """The jq text of ``tokens`` (ending in ``eof``): each as typed, then the blanks up to the next, comments gone.

    The text starts at the first token and compiles to the program the tokens were read from. Counted from there, every
    token stands on the line and at the column it was typed at, but one after a renamed call on its line. A call
    ``NAME(`` whose name ``renames`` maps is spelled with the new name, in string interpolations too; every other token
    keeps its text.
    """
    return "".join(_word(tok, following, renames) + following.gap for tok, following in pairwise(tokens))


def _word(tok: Token, following: Token, renames: Mapping[str, str]) -> str:
    if tok.kind == "ident" and following.kind == "op" and following.text == "(":
        return renames.get(tok.text, tok.text)
    if tok.kind == "str" and tok.interpolations:
        return _spelled_string(tok, renames)
    return _SIGILS.get(tok.kind, "") + tok.text


def _spelled_string(tok: Token, renames: Mapping[str, str]) -> str:
    parts = [tok.segments[0]]
    for program, segment in zip(tok.interpolations, tok.segments[1:], strict=True):
        parts.append(f"\\({program[0].gap}{spell(program, renames)})")
        parts.append(segment)
    return '"' + "".join(parts) + '"'


def walk_tokens(tokens: Iterable[Token]) -> Iterable[Token]:
    """Every token, a string's interpolated tokens included."""
    unread = [iter(tokens)]
    while unread:
        for tok in unread[-1]:
            yield tok
            if tok.interpolations:
                unread.append(chain.from_iterable(tok.interpolations))
                break
        else:
            unread.pop()


def _unscannable(c: str) -> UnboundedProgramError:
    """The refusal for a character no token form starts with."""
    if c == "$":
        return UnboundedProgramError("a '$' without a variable name")
    if c == "@":
        return UnboundedProgramError("an '@' without a format name")
    return UnboundedProgramError(f"an unrecognised character {c!r}")


def _string_token(text: str, i: int, gap: str) -> tuple[Token, int]:
    """The string token opening at ``text[i]``, its interpolations tokenized, and the index just past it.

    Raises :class:`UnboundedProgramError` where no string opens there: no token form starts with that character.
    """
    if text[i] != '"':
        raise _unscannable(text[i])
    segments: list[str] = []
    programs: list[tuple[Token, ...]] = []
    segment_start = j = i + 1
    while (stop := _STRING_STOP_RE.search(text, j)) is not None:
        j = stop.start()
        if text[j] == '"':
            segments.append(text[segment_start:j])
            return Token("str", text[i : j + 1], tuple(segments), tuple(programs), gap), j + 1
        if text.startswith("(", j + 1):
            segments.append(text[segment_start:j])
            program, segment_start = _scan(text, j + 2, in_interpolation=True)
            programs.append(tuple(program))
            j = segment_start
        else:
            j += 2
    raise UnboundedProgramError("an unterminated string")


def scan_string_literal(text: str, i: int) -> tuple[int, tuple[tuple[int, int], ...]]:
    r"""The end of the string literal opening at ``text[i]`` and the spans of its interpolated programs.

    The end is the index just past the closing quote; each span is the ``(start, end)`` of one ``\(...)`` program,
    between its parentheses. Inside an interpolation the parentheses balance across nested literals, whose own
    parentheses and quotes are content. An unterminated literal or interpolation and a ``#`` inside an interpolation
    raise :class:`UnboundedProgramError`.
    """
    j = i + 1
    interpolations: list[tuple[int, int]] = []
    while (stop := _STRING_STOP_RE.search(text, j)) is not None:
        j = stop.start()
        if text[j] == '"':
            return j + 1, tuple(interpolations)
        if text.startswith("(", j + 1):
            k = _interpolation_end(text, j + 2)
            interpolations.append((j + 2, k - 1))
            j = k
        else:
            j += 2
    raise UnboundedProgramError("an unterminated string")


def _interpolation_end(text: str, k: int) -> int:
    r"""``k`` is just past the ``(`` of ``\(``; the index just past its matching ``)``."""
    depth = 1
    while (stop := _INTERPOLATION_STOP_RE.search(text, k)) is not None:
        k = stop.start()
        c = text[k]
        if c == '"':
            k, _ = scan_string_literal(text, k)
            continue
        if c == "#":
            raise UnboundedProgramError("a comment inside a string interpolation")
        if c == "(":
            depth += 1
        else:
            depth -= 1
            if depth == 0:
                return k + 1
        k += 1
    raise UnboundedProgramError("an unterminated string interpolation")


def literal_string(tok: Token) -> str | None:
    """The value of a string token without interpolation, else ``None``."""
    if tok.interpolations:
        return None
    try:
        return json.loads(f'"{tok.segments[0]}"')
    except ValueError as exc:
        raise UnboundedProgramError("a string escape jq and JSON read differently") from exc
