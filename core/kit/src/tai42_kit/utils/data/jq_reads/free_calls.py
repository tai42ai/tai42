"""The functions a jq def or program calls free: the calls nothing inside it binds.

The calls are read from its tokens by jq's binding structure alone, so every jq a def may hold is read, not only
the subset the read analysis parses. In jq only a def binds a function name: the def's own ``name/arity`` and its
parameters (a ``$x`` parameter binds ``x/0`` too) inside its body, and its ``name/arity`` from the ``;`` that ends it
to the end of the expression it opens. An expression ends at the closer of the group it stands in: a ``)`` or a ``;``
of a parenthesised group or an argument list, a ``]`` or a slice's ``:``, a ``,`` or ``}`` of an object value, a
``then``, ``elif``, ``else`` or ``end`` of a conditional, the ``;`` of an enclosing def.
"""

from collections.abc import Sequence
from functools import cache
from typing import Final

from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError
from tai42_kit.utils.data.jq_reads.tokens import Token

__all__ = ["SYNTAX_CALLED_NAMES", "free_calls", "jq_builtins"]

SYNTAX_CALLED_NAMES: Final = frozenset(
    {
        "_assign",
        "_divide",
        "_equal",
        "_greater",
        "_greatereq",
        "_less",
        "_lesseq",
        "_minus",
        "_mod",
        "_modify",
        "_multiply",
        "_negate",
        "_notequal",
        "_plus",
        "error",
        "format",
        "recurse",
    }
)
"""The functions jq's own syntax calls with no name written: an operator, ``..``, a format, an interpolation, ``break``.

A def of one of these names in front of a program answers that syntax, and :func:`free_calls` does not report it.
"""

_EOF: Final = ("eof", "")
_SEMICOLON: Final = ("op", ";")
_CLOSE_PAREN: Final = ("op", ")")
_CLOSE_BRACKET: Final = ("op", "]")
_CLOSE_BRACE: Final = ("op", "}")
_COMMA: Final = ("op", ",")
_COLON: Final = ("op", ":")
_THEN: Final = ("kw", "then")
_ELIF: Final = ("kw", "elif")
_ELSE: Final = ("kw", "else")
_END: Final = ("kw", "end")
# Every token that ends an expression; a ``,`` ends one only inside an object, so it is not among them.
_CLOSERS: Final = frozenset(
    {_EOF, _SEMICOLON, _CLOSE_PAREN, _CLOSE_BRACKET, _CLOSE_BRACE, _COLON, _THEN, _ELIF, _ELSE, _END}
)
_LITERALS: Final = frozenset({"true", "false", "null"})
_KEY_TOKENS: Final = frozenset({"ident", "kw", "var", "num"})


@cache
def jq_builtins() -> frozenset[str]:
    """Every ``name/arity`` jq itself defines, as jq lists them."""
    import jq  # loaded where a program is read, as the binding is where one runs

    return frozenset(jq.compile("builtins").input_value(None).first())


def free_calls(definition: Sequence[Token]) -> frozenset[str]:
    """Every ``name/arity`` ``definition`` calls that its own defs and those defs' parameters do not bind.

    ``definition`` is one def's tokens, from ``def`` to the ``;`` that ends it, or a whole program's. A format
    (``@base64``), a literal (``true``) and ``break $label`` are not calls. Raises
    :class:`~tai42_kit.utils.data.jq_reads.errors.UnboundedProgramError` for a module reference (``lib::name``) or a
    module directive, which a jq program here never holds, and for tokens that are neither a def nor a program.
    """
    calls: set[str] = set()
    _CallWalk((*definition, Token("eof", "")), {}, calls).expression(frozenset({_EOF}))
    return frozenset(calls)


class _CallWalk:
    """One pass over a token run, adding the free calls of the expressions it reads to ``calls``.

    ``bound`` counts, for each ``name/arity``, the scopes that bind it where the pass stands; a string's interpolations
    are read by passes of their own over the same ``bound`` and ``calls``.
    """

    def __init__(self, tokens: Sequence[Token], bound: dict[str, int], calls: set[str]) -> None:
        self._toks = tokens
        self._i = 0
        self._bound = bound
        self._binds: list[str] = []
        self._calls = calls

    def _peek(self) -> Token:
        return self._toks[self._i]

    def _next(self) -> Token:
        tok = self._toks[self._i]
        self._i += 1
        return tok

    def _expect(self, closer: tuple[str, str]) -> None:
        tok = self._next()
        if (tok.kind, tok.text) != closer:
            raise UnboundedProgramError(_unexpected(tok))

    def _bind(self, key: str) -> None:
        self._bound[key] = self._bound.get(key, 0) + 1
        self._binds.append(key)

    def _unbind(self, mark: int) -> None:
        """Undo every binding made since ``mark`` of them stood."""
        while len(self._binds) > mark:
            key = self._binds.pop()
            if self._bound[key] == 1:
                del self._bound[key]
            else:
                self._bound[key] -= 1

    def expression(self, stops: frozenset[tuple[str, str]]) -> Token:
        """Read one expression, up to the token of ``stops`` that ends it, left unread; its defs end with it."""
        mark = len(self._binds)
        while True:
            tok = self._peek()
            if (tok.kind, tok.text) in stops:
                self._unbind(mark)
                return tok
            if (tok.kind, tok.text) in _CLOSERS:
                raise UnboundedProgramError(_unexpected(tok))
            self._next()
            if tok.kind == "kw":
                self._keyword(tok)
            elif tok.kind == "op":
                self._group(tok)
            elif tok.kind == "ident":
                self._ident(tok)
            elif tok.kind == "str":
                self._interpolations(tok)

    def _keyword(self, tok: Token) -> None:
        if tok.text == "def":
            self._def()
        elif tok.text == "if":
            self._conditional()
        elif tok.text in {"import", "include"}:
            raise UnboundedProgramError(f"'{tok.text}'")

    def _group(self, tok: Token) -> None:
        if tok.text == "(":
            self._arguments()
        elif tok.text == "[":
            self._brackets()
        elif tok.text == "{":
            self._object()

    def _ident(self, tok: Token) -> None:
        if self._peek().kind == "op" and self._peek().text == "::":
            raise UnboundedProgramError("a module reference '::'")
        bare = self._peek() != Token("op", "(")
        if (tok.text in _LITERALS and bare) or (tok.text == "break" and self._peek().kind == "var"):
            return
        arity = 0
        if self._peek().kind == "op" and self._peek().text == "(":
            self._next()
            arity = self._arguments()
        key = f"{tok.text}/{arity}"
        if key not in self._bound:
            self._calls.add(key)

    def _interpolations(self, tok: Token) -> None:
        for interpolation in tok.interpolations:
            _CallWalk(interpolation, self._bound, self._calls).expression(frozenset({_EOF}))

    def _def(self) -> None:
        """``NAME(PARAMS): BODY;`` after ``def``: binds its ``name/arity`` here, its parameters in its body."""
        name = self._next()
        if name.kind != "ident":
            raise UnboundedProgramError(_unexpected(name))
        params: list[str] = []
        if self._peek().kind == "op" and self._peek().text == "(":
            self._next()
            while True:
                param = self._next()
                if param.kind not in {"ident", "var"}:
                    raise UnboundedProgramError(_unexpected(param))
                params.append(f"{param.text}/0")
                closer = self._next()
                if (closer.kind, closer.text) == _CLOSE_PAREN:
                    break
                if (closer.kind, closer.text) != _SEMICOLON:
                    raise UnboundedProgramError(_unexpected(closer))
        self._expect(_COLON)
        self._bind(f"{name.text}/{len(params)}")
        mark = len(self._binds)
        for param in params:
            self._bind(param)
        self.expression(frozenset({_SEMICOLON}))
        self._unbind(mark)
        self._expect(_SEMICOLON)

    def _conditional(self) -> None:
        """``COND then A (elif COND then A)* (else B)? end`` after ``if``."""
        while True:
            self._next_of(self.expression(frozenset({_THEN})))
            closer = self._next_of(self.expression(frozenset({_ELIF, _ELSE, _END})))
            if closer == _ELSE:
                self._next_of(self.expression(frozenset({_END})))
                return
            if closer == _END:
                return

    def _arguments(self) -> int:
        """The ``;``-separated expressions after ``(`` up to its ``)``; returns how many there are."""
        count = 1
        while self._next_of(self.expression(frozenset({_SEMICOLON, _CLOSE_PAREN}))) == _SEMICOLON:
            count += 1
        return count

    def _brackets(self) -> None:
        """A collection, an index or a slice after ``[`` up to its ``]``."""
        while self._next_of(self.expression(frozenset({_COLON, _CLOSE_BRACKET}))) == _COLON:
            pass

    def _object(self) -> None:
        """The entries after ``{`` up to its ``}``: a key and its value."""
        while True:
            key = self._next()
            if (key.kind, key.text) == _CLOSE_BRACE:
                return
            self._key(key)
            if self._peek().kind == "op" and self._peek().text == ":":
                self._next()
                self.expression(frozenset({_COMMA, _CLOSE_BRACE}))
            closer = self._next()
            if (closer.kind, closer.text) == _CLOSE_BRACE:
                return
            if (closer.kind, closer.text) != _COMMA:
                raise UnboundedProgramError(_unexpected(closer))

    def _key(self, key: Token) -> None:
        """The key ``key`` starts: a word, a ``$name``, a string, a format and its string, or ``(E)``."""
        text = self._next() if key.kind == "fmt" else key
        if text.kind == "str":
            self._interpolations(text)
        elif (key.kind, key.text) == ("op", "("):
            self._arguments()
        elif key.kind not in _KEY_TOKENS:
            raise UnboundedProgramError(_unexpected(text))

    def _next_of(self, tok: Token) -> tuple[str, str]:
        """Consume ``tok``, the token the expression just read stopped at; returns its kind and text."""
        self._next()
        return tok.kind, tok.text


def _unexpected(tok: Token) -> str:
    if tok.kind == "eof":
        return "a truncated def"
    return f"an unexpected {tok.text!r}"
