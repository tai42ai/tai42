"""The defs of a jq prelude a program can reach.

A prelude is a run of top-level ``def NAME: BODY;`` / ``def NAME(PARAMS): BODY;`` declarations. A def body may read
every bound variable, as the program does.

A program reaches a def by naming it, and every def a reached body names, transitively. A def is matched by its name
over every arity, and a name a body binds locally (a filter parameter, an inner def) still reaches a prelude def of
that name, so the reached set is never smaller than the one jq resolves.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Final

from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError
from tai42_kit.utils.data.jq_reads.free_calls import free_calls
from tai42_kit.utils.data.jq_reads.tokens import Token, tokenize, walk_tokens

__all__ = ["PreludeDef", "ReadDefs", "prelude_definitions", "reach", "reached_prelude_defs", "read_defs"]

_OPENERS: Final = frozenset({"(", "[", "{"})
_CLOSERS: Final = frozenset({")", "]", "}"})


@dataclass(frozen=True)
class PreludeDef:
    """One top-level def of a prelude."""

    name: str
    position: int
    """Where the def stands in the prelude: ``0`` for the first def."""
    definition: tuple[Token, ...]
    """The whole definition's tokens, from ``def`` to the ``;`` that ends it."""
    body: tuple[Token, ...]
    """The body's tokens, ending in an ``eof`` token."""
    variables: frozenset[str]
    """Every ``$name`` the body names (its string interpolations included)."""
    names: frozenset[str]
    """Every identifier the body names (its string interpolations included): the defs it can call."""

    @property
    def arity(self) -> int:
        """How many parameters the def takes: its head's ``;``-separated names, ``0`` without a head."""
        head = self.definition[2]
        if head.kind != "op" or head.text != "(":
            return 0
        params = self.definition[3 : self.definition.index(Token("op", ")"))]
        return 1 + params.count(Token("op", ";"))


@dataclass(frozen=True)
class _PreludeDefs:
    by_name: Mapping[str, tuple[PreludeDef, ...]]
    unreadable: str | None
    """Why the prelude cannot be split into its defs, when it cannot."""


@dataclass(frozen=True)
class ReadDefs:
    """A text of defs, read: what a program that carries it is analysed with."""

    tokens: tuple[Token, ...]
    """Its tokens, without the ``eof`` that ends them."""
    calls: frozenset[str]
    """The ``name/arity`` it calls free."""
    refusal: str | None
    """Why it is not a run of top-level defs, when it is not."""


def read_defs(text: str) -> ReadDefs:
    """The defs of ``text``, read.

    Raises :class:`UnboundedProgramError` for a text that cannot be tokenized or read for its calls.
    """
    tokens = tokenize(text)
    calls = free_calls(tokens[:-1])
    try:
        prelude_definitions(tokens)
    except UnboundedProgramError as exc:
        return ReadDefs(tuple(tokens[:-1]), calls, f"{exc.reason} in the prelude")
    return ReadDefs(tuple(tokens[:-1]), calls, None)


@lru_cache(maxsize=1024)
def reached_prelude_defs(text: str, prelude: str) -> tuple[PreludeDef, ...]:
    """Every def of ``prelude`` the program ``text`` can reach, in prelude order.

    Raises :class:`UnboundedProgramError` when ``text`` or a non-empty ``prelude`` cannot be tokenized, or the
    prelude is not a run of top-level defs.
    """
    if not prelude.strip():
        return ()
    defs = _split_prelude(prelude)
    if defs.unreadable is not None:
        raise UnboundedProgramError(f"{defs.unreadable} in the prelude")
    out = reach(_names(tokenize(text)), defs.by_name, lambda definition: definition.names)
    return tuple(sorted(out, key=lambda definition: definition.position))


def reach[D](names: Iterable[str], by_name: Mapping[str, Sequence[D]], onward: Callable[[D], Iterable[str]]) -> list[D]:
    """Every def of ``by_name`` the ``names`` reach, in the order reached.

    A name reaches every def ``by_name`` holds under it, and each reached def reaches on through the names ``onward``
    gives for it, transitively.
    """
    reached: set[str] = set()
    pending = list(names)
    out: list[D] = []
    while pending:
        name = pending.pop()
        if name in reached:
            continue
        reached.add(name)
        for definition in by_name.get(name, ()):
            out.append(definition)
            pending.extend(onward(definition))
    return out


@lru_cache(maxsize=64)
def _split_prelude(prelude: str) -> _PreludeDefs:
    try:
        definitions = prelude_definitions(tokenize(prelude))
    except UnboundedProgramError as exc:
        return _PreludeDefs(by_name={}, unreadable=exc.reason)
    by_name: dict[str, list[PreludeDef]] = {}
    for definition in definitions:
        by_name.setdefault(definition.name, []).append(definition)
    return _PreludeDefs(by_name={name: tuple(rows) for name, rows in by_name.items()}, unreadable=None)


def prelude_definitions(tokens: Sequence[Token]) -> list[PreludeDef]:
    """The top-level defs of a tokenized prelude, in order.

    Raises :class:`UnboundedProgramError` when the tokens are not a run of top-level defs.
    """
    out: list[PreludeDef] = []
    i = 0
    while tokens[i].kind != "eof":
        def_start = i
        _expect(tokens[i], "kw", "def", "'def'")
        name_tok = tokens[i + 1]
        if name_tok.kind != "ident":
            raise UnboundedProgramError(_unexpected(name_tok, "a def name"))
        i += 2
        if tokens[i].kind == "op" and tokens[i].text == "(":
            i = _past_group(tokens, i)
            _expect(tokens[i - 1], "op", ")", "')'")
        _expect(tokens[i], "op", ":", "':'")
        start = i + 1
        i = _body_end(tokens, start)
        body = (*tokens[start:i], Token("eof", ""))
        out.append(
            PreludeDef(
                name=name_tok.text,
                position=len(out),
                definition=tuple(tokens[def_start : i + 1]),
                body=body,
                variables=frozenset(_variables(body)),
                names=frozenset(_names(body)),
            )
        )
        i += 1
    return out


def _past_group(tokens: Sequence[Token], i: int) -> int:
    """``tokens[i]`` opens a bracket group; the index just past the token that closes it."""
    depth = 0
    while True:
        tok = tokens[i]
        if tok.kind == "eof":
            raise UnboundedProgramError(_unexpected(tok, "')'"))
        if tok.kind == "op" and tok.text in _OPENERS:
            depth += 1
        elif tok.kind == "op" and tok.text in _CLOSERS:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1


def _body_end(tokens: Sequence[Token], i: int) -> int:
    """The index of the ``;`` that ends the def body starting at ``tokens[i]``.

    Outside every bracket group, an inner ``def`` opens a definition its own ``;`` closes, so the body ends at the
    first such ``;`` no inner def claims; a ``;`` inside a group (an argument list, a ``reduce``) never ends it.
    """
    depth = 0
    inner_defs = 0
    while True:
        tok = tokens[i]
        if tok.kind == "eof":
            raise UnboundedProgramError(_unexpected(tok, "';'"))
        if tok.kind == "op" and tok.text in _OPENERS:
            depth += 1
        elif tok.kind == "op" and tok.text in _CLOSERS:
            depth -= 1
        elif depth == 0 and tok.kind == "kw" and tok.text == "def":
            inner_defs += 1
        elif depth == 0 and tok.kind == "op" and tok.text == ";":
            if inner_defs == 0:
                return i
            inner_defs -= 1
        i += 1


def _expect(tok: Token, kind: str, text: str, expected: str) -> None:
    if tok.kind != kind or tok.text != text:
        raise UnboundedProgramError(_unexpected(tok, expected))


def _unexpected(tok: Token, expected: str) -> str:
    if tok.kind == "eof":
        return f"a truncated program (expected {expected})"
    return f"an unexpected {tok.text!r} (expected {expected})"


def _variables(tokens: Iterable[Token]) -> Iterable[str]:
    return (tok.text for tok in walk_tokens(tokens) if tok.kind == "var")


def _names(tokens: Iterable[Token]) -> Iterable[str]:
    return (tok.text for tok in walk_tokens(tokens) if tok.kind == "ident")
