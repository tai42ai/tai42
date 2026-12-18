"""The functions a jq def calls free: the calls nothing inside the def binds.

The calls are read from the def's tokens by jq's binding structure alone, so every jq a def may hold is read, not only
the subset the read analysis parses. In jq only a def binds a function name: the def's own ``name/arity`` and its
parameters (a ``$x`` parameter binds ``x/0`` too) inside its body, and its ``name/arity`` from the ``;`` that ends it
to the end of the expression it opens. An expression ends at the closer of the group it stands in: a ``)`` or a ``;``
of a parenthesised group or an argument list, a ``]`` or a slice's ``:``, a ``,`` or ``}`` of an object value, a
``then``, ``elif``, ``else`` or ``end`` of a conditional, the ``;`` of an enclosing def.
"""

from collections.abc import Sequence
from typing import Final

from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError
from tai42_kit.utils.data.jq_reads.tokens import Token

__all__ = ["free_calls"]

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
_KEY_TOKENS: Final = frozenset({"ident", "kw", "var", "fmt", "num"})


def free_calls(definition: Sequence[Token]) -> frozenset[str]:
    """Every ``name/arity`` the def ``definition`` calls that its parameters, its inner defs and itself do not bind.

    ``definition`` is one def's tokens, from ``def`` to the ``;`` that ends it. A format (``@base64``), a literal
    (``true``) and ``break $label`` are not calls. Raises
    :class:`~tai42_kit.utils.data.jq_reads.errors.UnboundedProgramError` for a module reference (``lib::name``) or a
    module directive, which a jq program here never holds, and for tokens that are not a def.
    """
    walk = _CallWalk((*definition, Token("eof", "")))
    walk.expression(frozenset(), frozenset({_EOF}))
    return frozenset(walk.calls)


class _CallWalk:
    """One pass over a token run, collecting the free calls of the expressions it reads."""

    def __init__(self, tokens: Sequence[Token]) -> None:
        self._toks = tokens
        self._i = 0
        self.calls: set[str] = set()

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

    def expression(self, bound: frozenset[str], stops: frozenset[tuple[str, str]]) -> Token:
        """Read one expression with the functions ``bound``, up to the token of ``stops`` that ends it, left unread."""
        local = set(bound)
        while True:
            tok = self._peek()
            if (tok.kind, tok.text) in stops:
                return tok
            if (tok.kind, tok.text) in _CLOSERS:
                raise UnboundedProgramError(_unexpected(tok))
            self._next()
            if tok.kind == "kw":
                self._keyword(tok, local)
            elif tok.kind == "op":
                self._group(tok, local)
            elif tok.kind == "ident":
                self._ident(tok, local)
            elif tok.kind == "str":
                self._interpolations(tok, local)

    def _keyword(self, tok: Token, local: set[str]) -> None:
        if tok.text == "def":
            local.add(self._def(frozenset(local)))
        elif tok.text == "if":
            self._conditional(frozenset(local))
        elif tok.text in {"import", "include"}:
            raise UnboundedProgramError(f"'{tok.text}'")

    def _group(self, tok: Token, local: set[str]) -> None:
        if tok.text == "(":
            self._arguments(frozenset(local))
        elif tok.text == "[":
            self._brackets(frozenset(local))
        elif tok.text == "{":
            self._object(frozenset(local))

    def _ident(self, tok: Token, local: set[str]) -> None:
        if self._peek().kind == "op" and self._peek().text == "::":
            raise UnboundedProgramError("a module reference '::'")
        if tok.text in _LITERALS or (tok.text == "break" and self._peek().kind == "var"):
            return
        arity = 0
        if self._peek().kind == "op" and self._peek().text == "(":
            self._next()
            arity = self._arguments(frozenset(local))
        key = f"{tok.text}/{arity}"
        if key not in local:
            self.calls.add(key)

    def _interpolations(self, tok: Token, local: set[str]) -> None:
        for interpolation in tok.interpolations:
            walk = _CallWalk(interpolation)
            walk.expression(frozenset(local), frozenset({_EOF}))
            self.calls |= walk.calls

    def _def(self, bound: frozenset[str]) -> str:
        """``NAME(PARAMS): BODY;`` after ``def``: reads the body, returns the ``name/arity`` the def binds after it."""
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
        key = f"{name.text}/{len(params)}"
        self.expression(bound | {key, *params}, frozenset({_SEMICOLON}))
        self._expect(_SEMICOLON)
        return key

    def _conditional(self, bound: frozenset[str]) -> None:
        """``COND then A (elif COND then A)* (else B)? end`` after ``if``."""
        while True:
            self._next_of(self.expression(bound, frozenset({_THEN})))
            closer = self._next_of(self.expression(bound, frozenset({_ELIF, _ELSE, _END})))
            if closer == _ELSE:
                self._next_of(self.expression(bound, frozenset({_END})))
                return
            if closer == _END:
                return

    def _arguments(self, bound: frozenset[str]) -> int:
        """The ``;``-separated expressions after ``(`` up to its ``)``; returns how many there are."""
        count = 1
        while self._next_of(self.expression(bound, frozenset({_SEMICOLON, _CLOSE_PAREN}))) == _SEMICOLON:
            count += 1
        return count

    def _brackets(self, bound: frozenset[str]) -> None:
        """A collection, an index or a slice after ``[`` up to its ``]``."""
        while self._next_of(self.expression(bound, frozenset({_COLON, _CLOSE_BRACKET}))) == _COLON:
            pass

    def _object(self, bound: frozenset[str]) -> None:
        """The entries after ``{`` up to its ``}``: a key (a word, a ``$name``, a string, ``(E)``) and its value."""
        while True:
            key = self._next()
            if (key.kind, key.text) == _CLOSE_BRACE:
                return
            if key.kind == "str":
                self._interpolations(key, set(bound))
            elif (key.kind, key.text) == ("op", "("):
                self._arguments(bound)
            elif key.kind not in _KEY_TOKENS:
                raise UnboundedProgramError(_unexpected(key))
            if self._peek().kind == "op" and self._peek().text == ":":
                self._next()
                self.expression(bound, frozenset({_COMMA, _CLOSE_BRACE}))
            closer = self._next()
            if (closer.kind, closer.text) == _CLOSE_BRACE:
                return
            if (closer.kind, closer.text) != _COMMA:
                raise UnboundedProgramError(_unexpected(closer))

    def _next_of(self, tok: Token) -> tuple[str, str]:
        """Consume ``tok``, the token the expression just read stopped at; returns its kind and text."""
        self._next()
        return tok.kind, tok.text


def _unexpected(tok: Token) -> str:
    if tok.kind == "eof":
        return "a truncated def"
    return f"an unexpected {tok.text!r}"
