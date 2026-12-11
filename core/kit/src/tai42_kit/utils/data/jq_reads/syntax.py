"""The parser of the jq subset the read analysis reads: a program's tokens into a tree of syntax nodes.

A program outside the subset — or one that is not valid jq — raises :class:`UnboundedProgramError` naming the
first construct it cannot read. A comparison keeps its operator and a scalar literal its text, so a comparison
against a literal can be judged (:func:`literal_value`).
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, NamedTuple

from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError
from tai42_kit.utils.data.jq_reads.tokens import Token, literal_string

__all__ = [
    "JqLiteral",
    "JqParser",
    "SyntaxNode",
    "literal_value",
]

_ASSIGNMENT_OPERATORS: Final = frozenset({"=", "|=", "+=", "-=", "*=", "/=", "%=", "//="})
_INPUT_FUNCTIONS: Final = frozenset({"input", "inputs"})


@dataclass(frozen=True)
class SyntaxNode:
    """One node of a parsed program."""

    kind: str
    children: tuple["SyntaxNode", ...] = ()
    # a field / key name, a variable or function name, an operator, a scalar literal's text, or the bound a
    # one-bound slice gives ("lower" for `[i:]`, "upper" for `[:j]`)
    name: str = ""
    toks: tuple[Token, ...] = ()  # a string's token (its parsed interpolations are its children), or a def's params
    extra: tuple[tuple["SyntaxNode", ...], ...] = field(default=())


class JqParser:
    """A recursive-descent parser for the analysed jq subset, with jq's precedence.

    Loosest to tightest: ``|`` (right), ``,``, ``E as $x | body`` (whose source is everything tighter than ``,``
    and whose body runs to the end of the enclosing pipe), ``//`` (right), the assignments (``=``, ``|=``, ``+=``,
    …, non-associative), ``or``, ``and``, the comparisons, ``+ -``, ``* / %``, unary ``-``, postfix terms. ``try``
    takes a postfix term as its body and its handler. A unary ``-`` over a number literal is the negative literal.
    ``def NAME(PARAMS): BODY; REST`` opens a pipe and scopes over REST, the rest of that pipe.

    A call is resolved as jq resolves it, by name and arity in the scope it stands in: a ``local_call`` of a def or
    a def's parameter, a ``recursive_call`` of a def inside its own body, else a ``call`` of a builtin.
    """

    def __init__(self, tokens: Sequence[Token], functions: Mapping[str, str] | None = None) -> None:
        """Parse ``tokens`` (ending in ``eof``) where ``functions`` maps each bound ``name/arity`` to its call kind."""
        self._toks = tokens
        self._i = 0
        self._functions: Mapping[str, str] = functions or {}

    def _peek(self) -> Token:
        return self._toks[self._i]

    def _next(self) -> Token:
        tok = self._toks[self._i]
        self._i += 1
        return tok

    def _at(self, kind: str, text: str | None = None) -> bool:
        tok = self._peek()
        return tok.kind == kind and (text is None or tok.text == text)

    def _at_op(self, text: str) -> bool:
        return self._at("op", text)

    def _expect_op(self, text: str) -> None:
        tok = self._next()
        if tok.kind != "op" or tok.text != text:
            raise UnboundedProgramError(_describe_unexpected(tok, f"'{text}'"))

    def _expect_kw(self, text: str) -> None:
        tok = self._next()
        if tok.kind != "kw" or tok.text != text:
            raise UnboundedProgramError(_describe_unexpected(tok, f"'{text}'"))

    def parse_program(self) -> SyntaxNode:
        """The whole program; trailing tokens are refused."""
        node = self.parse_pipe()
        tok = self._peek()
        if tok.kind != "eof":
            raise UnboundedProgramError(_describe_unexpected(tok, "the end of the program"))
        return node

    def parse_pipe(self) -> SyntaxNode:
        """A pipe, the loosest production."""
        self._refuse_definition()
        if self._at("kw", "def"):
            return self._parse_def()
        left = self._parse_comma()
        if self._at_op("|"):
            self._next()
            right = self.parse_pipe()
            return SyntaxNode("pipe", (left, right))
        return left

    def _refuse_definition(self) -> None:
        tok = self._peek()
        if tok.kind == "kw" and tok.text in {"label", "import", "include"}:
            raise UnboundedProgramError(f"'{tok.text}'")

    def _parse_def(self) -> SyntaxNode:
        """``def NAME: BODY; REST`` or ``def NAME(P; …): BODY; REST``; a parameter is a filter or a ``$x`` value."""
        self._next()
        name = self._next()
        if name.kind != "ident":
            raise UnboundedProgramError(_describe_unexpected(name, "a function name"))
        params: list[Token] = []
        if self._at_op("("):
            self._next()
            params.append(self._parse_param())
            while self._at_op(";"):
                self._next()
                params.append(self._parse_param())
            self._expect_op(")")
        self._expect_op(":")
        key, outer = f"{name.text}/{len(params)}", self._functions
        self._functions = {**outer, key: "recursive_call", **{f"{param.text}/0": "local_call" for param in params}}
        body = self.parse_pipe()
        self._expect_op(";")
        self._functions = {**outer, key: "local_call"}
        rest = self.parse_pipe()
        self._functions = outer
        return SyntaxNode("def", (body, rest), name=name.text, toks=tuple(params))

    def _parse_param(self) -> Token:
        tok = self._next()
        if tok.kind not in {"ident", "var"}:
            raise UnboundedProgramError(_describe_unexpected(tok, "a parameter name"))
        return tok

    def _parse_comma(self) -> SyntaxNode:
        node = self._parse_binding()
        while self._at_op(","):
            self._next()
            node = SyntaxNode("comma", (node, self._parse_binding()))
        return node

    def _parse_binding(self) -> SyntaxNode:
        source = self._parse_alternative()
        if not self._at("kw", "as"):
            return source
        self._next()
        name = self._parse_binding_name()
        self._expect_op("|")
        body = self.parse_pipe()
        return SyntaxNode("as", (source, body), name=name)

    def _parse_binding_name(self) -> str:
        tok = self._next()
        if tok.kind != "var":
            raise UnboundedProgramError("a destructuring binding")
        if self._at_op("?//"):
            raise UnboundedProgramError("a destructuring alternative '?//'")
        return tok.text

    def _parse_alternative(self) -> SyntaxNode:
        left = self._parse_assignment()
        if self._at_op("//"):
            self._next()
            return SyntaxNode("alt", (left, self._parse_alternative()))
        return left

    def _parse_assignment(self) -> SyntaxNode:
        left = self._parse_or()
        tok = self._peek()
        if tok.kind != "op" or tok.text not in _ASSIGNMENT_OPERATORS:
            return left
        self._next()
        node = SyntaxNode("assign", (left, self._parse_or()), name=tok.text)
        after = self._peek()
        if after.kind == "op" and after.text in _ASSIGNMENT_OPERATORS:
            raise UnboundedProgramError(f"an unexpected {after.text!r} (assignments do not chain)")
        return node

    def _parse_or(self) -> SyntaxNode:
        node = self._parse_and()
        while self._at("kw", "or"):
            self._next()
            node = SyntaxNode("consume_op", (node, self._parse_and()), name="or")
        return node

    def _parse_and(self) -> SyntaxNode:
        node = self._parse_comparison()
        while self._at("kw", "and"):
            self._next()
            node = SyntaxNode("consume_op", (node, self._parse_comparison()), name="and")
        return node

    def _parse_comparison(self) -> SyntaxNode:
        node = self._parse_additive()
        tok = self._peek()
        if tok.kind == "op" and tok.text in {"==", "!=", "<", "<=", ">", ">="}:
            self._next()
            node = SyntaxNode("compare", (node, self._parse_additive()), name=tok.text)
        return node

    def _parse_additive(self) -> SyntaxNode:
        node = self._parse_multiplicative()
        while self._peek().kind == "op" and self._peek().text in {"+", "-"}:
            tok = self._next()
            node = SyntaxNode("consume_op", (node, self._parse_multiplicative()), name=tok.text)
        return node

    def _parse_multiplicative(self) -> SyntaxNode:
        node = self._parse_unary()
        while self._peek().kind == "op" and self._peek().text in {"*", "/", "%"}:
            tok = self._next()
            node = SyntaxNode("consume_op", (node, self._parse_unary()), name=tok.text)
        return node

    def _parse_unary(self) -> SyntaxNode:
        if self._at_op("-"):
            self._next()
            operand = self._parse_unary()
            if operand.kind == "number":
                text = operand.name
                return SyntaxNode("number", name=text[1:] if text.startswith("-") else f"-{text}")
            return SyntaxNode("consume_op", (operand,), name="-")
        return self.parse_postfix()

    def parse_postfix(self) -> SyntaxNode:
        """A term with its path steps and ``?``."""
        node = self._parse_term()
        while True:
            tok = self._peek()
            if tok.kind == "field":
                self._next()
                node = SyntaxNode("key", (node,), name=tok.text)
            elif tok.kind == "dot" and self._toks[self._i + 1].kind == "str":
                self._next()
                node = self._string_step(node, self._next())
            elif tok.kind == "dot" and self._toks[self._i + 1].kind == "op" and self._toks[self._i + 1].text == "[":
                self._next()
                node = self._parse_bracket(node)
            elif tok.kind == "op" and tok.text == "[":
                node = self._parse_bracket(node)
            elif tok.kind == "op" and tok.text == "?":
                self._next()
            else:
                return node

    def _string_step(self, target: SyntaxNode, tok: Token) -> SyntaxNode:
        literal = literal_string(tok)
        if literal is not None:
            return SyntaxNode("key", (target,), name=literal)
        return SyntaxNode("dynamic_index", (target, self._parse_string(tok)))

    def _parse_bracket(self, target: SyntaxNode) -> SyntaxNode:
        self._expect_op("[")
        if self._at_op("]"):
            self._next()
            return SyntaxNode("iterate", (target,))
        if self._at_op(":"):
            self._next()
            upper = self.parse_pipe()
            self._expect_op("]")
            return SyntaxNode("slice", (target, upper), name="upper")
        start = self._toks[self._i]
        index = self.parse_pipe()
        if self._at_op(":"):
            self._next()
            if self._at_op("]"):
                self._next()
                return SyntaxNode("slice", (target, index), name="lower")
            upper = self.parse_pipe()
            self._expect_op("]")
            return SyntaxNode("slice", (target, index, upper))
        self._expect_op("]")
        if index.kind == "string" and start.kind == "str":
            literal = literal_string(start)
            if literal is not None:
                return SyntaxNode("key", (target,), name=literal)
        if index.kind == "number":
            return SyntaxNode("number_index", (target,), name=index.name)
        numbers = _comma_numbers(index)
        if numbers is not None:
            return SyntaxNode("number_indexes", (target,), name=",".join(numbers))
        return SyntaxNode("dynamic_index", (target, index))

    def _parse_term(self) -> SyntaxNode:
        tok = self._next()
        parse = _TERM_PARSERS.get(tok.kind)
        if parse is None:
            raise UnboundedProgramError(_describe_unexpected(tok, "an expression"))
        return parse(self, tok)

    def _parse_dot_term(self, tok: Token) -> SyntaxNode:
        if self._at("str"):
            return self._string_step(SyntaxNode("identity"), self._next())
        if self._at_op("["):
            return self._parse_bracket(SyntaxNode("identity"))
        return SyntaxNode("identity")

    def _parse_format_term(self, tok: Token) -> SyntaxNode:
        if self._at("str"):
            return self._parse_string(self._next(), name=f"@{tok.text}")
        return SyntaxNode("call", name=f"@{tok.text}")

    def _parse_var_term(self, tok: Token) -> SyntaxNode:
        if tok.text == "ENV":
            raise UnboundedProgramError("'$ENV'")
        return SyntaxNode("var", name=tok.text)

    def _parse_op_term(self, tok: Token) -> SyntaxNode:
        if tok.text == "(":
            inner = self.parse_pipe()
            self._expect_op(")")
            return inner
        if tok.text == "[":
            if self._at_op("]"):
                self._next()
                return SyntaxNode("literal")
            inner = self.parse_pipe()
            self._expect_op("]")
            return SyntaxNode("collect", (inner,))
        if tok.text == "{":
            return self._parse_object()
        raise UnboundedProgramError(_describe_unexpected(tok, "an expression"))

    def _parse_keyword_term(self, tok: Token) -> SyntaxNode:
        if tok.text == "if":
            return self._parse_if()
        if tok.text == "try":
            body = self.parse_postfix()
            if self._at("kw", "catch"):
                self._next()
                return SyntaxNode("try", (body, self.parse_postfix()))
            return SyntaxNode("try", (body,))
        if tok.text in {"reduce", "foreach"}:
            return self._parse_fold(tok.text)
        if tok.text == "__loc__":
            raise UnboundedProgramError("'__loc__' without '$'")
        raise UnboundedProgramError(f"'{tok.text}'")

    def _parse_if(self) -> SyntaxNode:
        branches: list[SyntaxNode] = []
        cond = self.parse_pipe()
        self._expect_kw("then")
        branches.extend((cond, self.parse_pipe()))
        while self._at("kw", "elif"):
            self._next()
            cond = self.parse_pipe()
            self._expect_kw("then")
            branches.extend((cond, self.parse_pipe()))
        if self._at("kw", "else"):
            self._next()
            otherwise = self.parse_pipe()
            self._expect_kw("end")
            return SyntaxNode("if", tuple(branches), extra=((otherwise,),))
        self._expect_kw("end")
        return SyntaxNode("if", tuple(branches))

    def _parse_fold(self, which: str) -> SyntaxNode:
        source = self._parse_alternative()
        self._expect_kw("as")
        name = self._parse_binding_name()
        self._expect_op("(")
        init = self.parse_pipe()
        self._expect_op(";")
        update = self.parse_pipe()
        parts = [source, init, update]
        if which == "foreach" and self._at_op(";"):
            self._next()
            parts.append(self.parse_pipe())
        self._expect_op(")")
        return SyntaxNode(which, tuple(parts), name=name)

    def _parse_call(self, tok: Token) -> SyntaxNode:
        if self._at_op("::"):
            raise UnboundedProgramError("a module reference '::'")
        if tok.text in {"true", "false", "null"}:
            return SyntaxNode("literal", name=tok.text)
        if tok.text in _INPUT_FUNCTIONS:
            raise UnboundedProgramError(f"'{tok.text}'")
        args: list[SyntaxNode] = []
        if self._at_op("("):
            self._next()
            args.append(self.parse_pipe())
            while self._at_op(";"):
                self._next()
                args.append(self.parse_pipe())
            self._expect_op(")")
        return SyntaxNode(self._functions.get(f"{tok.text}/{len(args)}", "call"), tuple(args), name=tok.text)

    def _parse_string(self, tok: Token, name: str = "") -> SyntaxNode:
        """A string term; its interpolations are parsed in the scope the string stands in."""
        interpolations = (JqParser(program, self._functions).parse_program() for program in tok.interpolations)
        return SyntaxNode("string", tuple(interpolations), name=name, toks=(tok,))

    def _parse_object(self) -> SyntaxNode:
        entries: list[SyntaxNode] = []
        if self._at_op("}"):
            self._next()
            return SyntaxNode("object", ())
        while True:
            entries.append(self._parse_object_entry())
            if self._at_op(","):
                self._next()
                continue
            self._expect_op("}")
            return SyntaxNode("object", tuple(entries))

    def _parse_object_entry(self) -> SyntaxNode:
        tok = self._next()
        if tok.kind in {"ident", "kw"}:
            return self._parse_word_entry(tok)
        if tok.kind == "var":
            var = self._parse_var_term(tok)
            if self._at_op(":"):
                self._next()
                return SyntaxNode("entry", (var, self._parse_object_value()))
            return SyntaxNode("entry", (var,))
        if tok.kind == "str":
            return self._parse_string_entry(tok)
        if tok.kind == "op" and tok.text == "(":
            key = self.parse_pipe()
            self._expect_op(")")
            self._expect_op(":")
            return SyntaxNode("entry", (key, self._parse_object_value()))
        raise UnboundedProgramError(_describe_unexpected(tok, "an object key"))

    def _parse_word_entry(self, tok: Token) -> SyntaxNode:
        if self._at_op(":"):
            self._next()
            return SyntaxNode("entry", (self._parse_object_value(),))
        if tok.text == "__loc__":
            raise UnboundedProgramError("'__loc__' without '$'")
        return SyntaxNode("entry", (SyntaxNode("key", (SyntaxNode("identity"),), name=tok.text),))

    def _parse_string_entry(self, tok: Token) -> SyntaxNode:
        key = self._parse_string(tok)
        if self._at_op(":"):
            self._next()
            return SyntaxNode("entry", (key, self._parse_object_value()))
        literal = literal_string(tok)
        if literal is not None:
            return SyntaxNode("entry", (SyntaxNode("key", (SyntaxNode("identity"),), name=literal),))
        return SyntaxNode("entry", (key, SyntaxNode("dynamic_index", (SyntaxNode("identity"), key))))

    def _parse_object_value(self) -> SyntaxNode:
        node = self._parse_alternative()
        if self._at_op("|"):
            self._next()
            return SyntaxNode("pipe", (node, self._parse_object_value()))
        if self._at("kw", "as"):
            raise UnboundedProgramError("a binding inside an object value")
        return node


_TERM_PARSERS: Final[dict[str, Callable[[JqParser, Token], SyntaxNode]]] = {
    "dot": JqParser._parse_dot_term,
    "field": lambda _parser, tok: SyntaxNode("key", (SyntaxNode("identity"),), name=tok.text),
    "dotdot": lambda _parser, _tok: SyntaxNode("recurse"),
    "num": lambda _parser, tok: SyntaxNode("number", name=tok.text),
    "str": JqParser._parse_string,
    "fmt": JqParser._parse_format_term,
    "var": JqParser._parse_var_term,
    "op": JqParser._parse_op_term,
    "kw": JqParser._parse_keyword_term,
    "ident": JqParser._parse_call,
}


def _comma_numbers(node: SyntaxNode) -> list[str] | None:
    """The number literals a comma of number literals (``1, 2``) yields, in order; ``None`` for any other node."""
    if node.kind == "number":
        return [node.name]
    if node.kind != "comma":
        return None
    first, second = (_comma_numbers(child) for child in node.children)
    return None if first is None or second is None else first + second


def _describe_unexpected(tok: Token, expected: str) -> str:
    if tok.kind == "eof":
        return f"a truncated program (expected {expected})"
    return f"an unexpected {tok.text!r} (expected {expected})"


# --- literals -------------------------------------------------------------------------------------------------


class JqLiteral(NamedTuple):
    """A scalar literal operand of a jq comparison."""

    category: str
    """The literal's jq value category: ``string``, ``number``, ``boolean`` or ``null``."""
    display: str
    """The literal as the author wrote it (a string with its quotes), shown in an error message."""
    known: bool
    """Whether the literal's value is a constant the enum-membership check can decide on."""
    value: Any
    """The constant value when ``known`` (a number as a ``float``: jq has one number type), else ``None``."""


def literal_value(node: SyntaxNode) -> JqLiteral | None:
    r"""The scalar literal ``node`` is, or ``None`` when it is no scalar literal.

    A string carrying ``\(...)`` interpolation, or a format string (``@base64 "…"``), is a string whose value is
    not a constant (``known`` is false), so the enum-membership check never decides on it. ``null`` is a presence
    test, never an enum member check, so it is not ``known`` either.
    """
    if node.kind == "number":
        return JqLiteral("number", node.name, True, float(node.name))
    if node.kind == "literal" and node.name in ("true", "false"):
        return JqLiteral("boolean", node.name, True, node.name == "true")
    if node.kind == "literal" and node.name == "null":
        return JqLiteral("null", node.name, False, None)
    if node.kind == "string":
        tok = node.toks[0]
        value = None if node.name else literal_string(tok)
        return JqLiteral("string", f"{node.name} {tok.text}" if node.name else tok.text, value is not None, value)
    return None
