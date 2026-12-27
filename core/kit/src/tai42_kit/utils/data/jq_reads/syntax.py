"""The parser of the jq subset the read analysis reads: a program's tokens into a tree of syntax nodes.

A program outside the subset — or one that is not valid jq — raises :class:`UnboundedProgramError` naming the
first construct it cannot read. A comparison keeps its operator and a scalar literal its text, so a comparison
against a literal can be judged (:func:`literal_value`).
"""

from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Any, Final, NamedTuple

from tai42_kit.utils.data.jq_reads.destructuring import (
    ArrayPattern,
    ObjectPattern,
    Pattern,
    PatternEntry,
    VariablePattern,
    destructure,
)
from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError
from tai42_kit.utils.data.jq_reads.syntax_node import SyntaxNode
from tai42_kit.utils.data.jq_reads.tokens import Token, literal_string

__all__ = [
    "JqLiteral",
    "JqParser",
    "literal_value",
]

_ASSIGNMENT_OPERATORS: Final = frozenset({"=", "|=", "+=", "-=", "*=", "/=", "%=", "//="})
_INPUT_FUNCTIONS: Final = frozenset({"input", "inputs"})


class JqParser:
    """A recursive-descent parser for the analysed jq subset, with jq's precedence.

    Loosest to tightest: ``|`` (right), ``,``, ``//`` (right), the assignments (``=``, ``|=``, ``+=``, …,
    non-associative), ``or``, ``and``, the comparisons, ``+ -``, ``* / %``, unary ``-``, postfix terms. ``try``
    takes a postfix term as its body and its handler. A unary ``-`` over a number literal is the negative literal.
    The source of ``E as $x | body`` is everything tighter than ``,`` and its body runs to the end of the enclosing
    pipe, as the libjq 1.8 that runs the programs groups it: ``a // b as $x | body`` is ``(a // b) as $x | body``
    and ``try a as $x | body`` is ``(try a) as $x | body``.
    A run of ``def NAME(PARAMS): BODY;`` opens a pipe; each def scopes over the defs after it and REST, the rest of
    that pipe.

    A chain of one operator is one node of its parts, read in a loop, so a long flat program is a wide tree, never a
    deep one: a ``pipe`` holds its stages, among them the binding stages
    (:data:`~tai42_kit.utils.data.jq_reads.syntax_node.BINDING_STAGES`: an ``as`` holds its source and binds for the
    stages after it, a ``defs`` holds its run of defs); a ``comma`` holds its operands, an ``alt`` its operands
    (``a // b // c`` is ``a // (b // c)``), a ``consume_op`` ``and`` / ``or`` its operands, and an ``arithmetic``
    node the operands of ``+ -`` or of ``* / %`` with the operators between them. A comma whose last operand binds
    (``a, E as $x | REST``) holds a pipe of that binding and REST as its last operand.

    A destructuring pattern (``E as [$a, {k: $b}] | REST``, and after ``as`` in ``reduce`` / ``foreach``) is parsed
    into the plain ``as`` stages it stands for (:func:`~tai42_kit.utils.data.jq_reads.destructuring.destructure`);
    in a fold they open its update and its extract.

    A call is resolved as jq resolves it, by name and arity in the scope it stands in: a ``local_call`` of a def or
    a def's parameter, a ``recursive_call`` of a def inside its own body, else a ``call`` of a builtin. A builtin jq
    defines in jq by a body of the subset is parsed into that body (:data:`_DEFINED_BUILTINS`), unless
    ``inline_builtins`` is false, which keeps it a ``call``.
    """

    def __init__(self, tokens: Sequence[Token], *, inline_builtins: bool = True) -> None:
        """Parse ``tokens`` (ending in ``eof``)."""
        self._toks = tokens
        self._inline_builtins = inline_builtins
        self._i = 0
        # each bound ``name/arity`` and its call kind, at the point the parser stands
        self._functions: dict[str, str] = {}
        # the fresh variables bound to the values patterns destructure, so far
        self._destructured = 0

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
        return self._parse_stages([])

    def _parse_stages(self, stages: list[SyntaxNode]) -> SyntaxNode:
        """The pipe of ``stages`` and the stages after them, up to the end of the pipe.

        A binding or a run of defs scopes over the rest of the pipe; the defs are unbound where the pipe ends.
        """
        bound: list[tuple[str, str | None]] = []
        while True:
            self._refuse_definition()
            if self._at("kw", "def"):
                stages.append(self._parse_defs(bound))
                continue
            operands = [self._parse_alternative()]
            while self._at_op(","):
                self._next()
                operands.append(self._parse_alternative())
            if self._at("kw", "as"):
                binding = self._parse_binding(operands.pop())
                if not operands:
                    stages.extend(binding)
                    continue
                stages.append(SyntaxNode("comma", (*operands, self._parse_stages(binding))))
                break
            stages.append(_joined("comma", operands))
            if not self._at_op("|"):
                break
            self._next()
        self._unbind(bound)
        return _joined("pipe", stages)

    def _refuse_definition(self) -> None:
        tok = self._peek()
        if tok.kind == "kw" and tok.text in {"label", "import", "include"}:
            raise UnboundedProgramError(f"'{tok.text}'")

    def _parse_defs(self, bound: list[tuple[str, str | None]]) -> SyntaxNode:
        """A run of defs, ``def NAME: BODY; …``: one ``defs`` stage of each def in order.

        A def is bound for the defs after it and for the rest of the pipe; ``bound`` keeps what it shadows.
        """
        defs: list[SyntaxNode] = []
        while self._at("kw", "def"):
            definition = self._parse_def()
            self._bind(f"{definition.name}/{len(definition.toks)}", "local_call", bound)
            defs.append(definition)
        return SyntaxNode("defs", tuple(defs))

    def _parse_def(self) -> SyntaxNode:
        """``def NAME: BODY;`` or ``def NAME(P; …): BODY;``; a parameter is a filter or a ``$x`` value."""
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
        bound: list[tuple[str, str | None]] = []
        self._bind(f"{name.text}/{len(params)}", "recursive_call", bound)
        for param in params:
            self._bind(f"{param.text}/0", "local_call", bound)
        body = self.parse_pipe()
        self._expect_op(";")
        self._unbind(bound)
        return SyntaxNode("def", (body,), name=name.text, toks=tuple(params))

    def _bind(self, key: str, kind: str, bound: list[tuple[str, str | None]]) -> None:
        """Bind ``key`` to the call ``kind``, keeping in ``bound`` what it shadows so :meth:`_unbind` restores it."""
        bound.append((key, self._functions.get(key)))
        self._functions[key] = kind

    def _unbind(self, bound: list[tuple[str, str | None]]) -> None:
        """Restore every binding ``bound`` shadowed, latest first."""
        for key, shadowed in reversed(bound):
            if shadowed is None:
                del self._functions[key]
            else:
                self._functions[key] = shadowed

    def _parse_param(self) -> Token:
        tok = self._next()
        if tok.kind not in {"ident", "var"}:
            raise UnboundedProgramError(_describe_unexpected(tok, "a parameter name"))
        return tok

    def _parse_binding(self, source: SyntaxNode) -> list[SyntaxNode]:
        """``source as PATTERN |``: the ``as`` stages binding the pattern's variables for the rest of the pipe."""
        self._expect_kw("as")
        name, stages = self._parse_binding_pattern()
        self._expect_op("|")
        return [SyntaxNode("as", (source,), name=name), *stages]

    def _parse_binding_pattern(self) -> tuple[str, tuple[SyntaxNode, ...]]:
        """The pattern after ``as``: the name its value is bound to, and the stages binding its variables from it.

        The alternative ``P1 ?// P2`` is refused: an error raised by the body under one alternative's bindings re-runs
        the body under the next one, a control flow no plain binding stands for.
        """
        pattern = self._parse_pattern()
        if self._at_op("?//"):
            raise UnboundedProgramError("a destructuring alternative '?//'")
        return destructure(pattern, self._fresh_variable)

    def _fresh_variable(self) -> str:
        """A variable name no program can write: ``#`` opens a comment, so no identifier holds it."""
        self._destructured += 1
        return f"destructured#{self._destructured}"

    def _parse_pattern(self) -> Pattern:
        tok = self._next()
        if tok.kind == "var":
            return VariablePattern(tok.text)
        if tok.kind == "op" and tok.text == "[":
            elements = [self._parse_pattern()]
            while self._at_op(","):
                self._next()
                elements.append(self._parse_pattern())
            self._expect_op("]")
            return ArrayPattern(tuple(elements))
        if tok.kind == "op" and tok.text == "{":
            entries = [self._parse_pattern_entry()]
            while self._at_op(","):
                self._next()
                entries.append(self._parse_pattern_entry())
            self._expect_op("}")
            return ObjectPattern(tuple(entries))
        raise UnboundedProgramError(_describe_unexpected(tok, "a binding pattern"))

    def _parse_pattern_entry(self) -> PatternEntry:
        """``$name``, ``$name: PATTERN``, or a key (a word, a string, ``(E)``) and ``: PATTERN``."""
        tok = self._next()
        if tok.kind == "var":
            if not self._at_op(":"):
                return PatternEntry(tok.text, tok.text, None)
            self._next()
            return PatternEntry(tok.text, tok.text, self._parse_pattern())
        key: str | SyntaxNode
        if tok.kind in {"ident", "kw"}:
            key = tok.text
        elif tok.kind == "str":
            literal = literal_string(tok)
            key = self._parse_string(tok) if literal is None else literal
        elif tok.kind == "fmt" and self._at("str"):
            key = self._parse_string(self._next(), name=f"@{tok.text}")
        elif tok.kind == "op" and tok.text == "(":
            key = self.parse_pipe()
            self._expect_op(")")
        else:
            raise UnboundedProgramError(_describe_unexpected(tok, "a pattern key"))
        self._expect_op(":")
        return PatternEntry(key, None, self._parse_pattern())

    def _parse_alternative(self) -> SyntaxNode:
        operands = [self._parse_assignment()]
        while self._at_op("//"):
            self._next()
            operands.append(self._parse_assignment())
        return _joined("alt", operands)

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
        operands = [self._parse_and()]
        while self._at("kw", "or"):
            self._next()
            operands.append(self._parse_and())
        return _joined("consume_op", operands, name="or")

    def _parse_and(self) -> SyntaxNode:
        operands = [self._parse_comparison()]
        while self._at("kw", "and"):
            self._next()
            operands.append(self._parse_comparison())
        return _joined("consume_op", operands, name="and")

    def _parse_comparison(self) -> SyntaxNode:
        node = self._parse_additive()
        tok = self._peek()
        if tok.kind == "op" and tok.text in {"==", "!=", "<", "<=", ">", ">="}:
            self._next()
            node = SyntaxNode("compare", (node, self._parse_additive()), name=tok.text)
        return node

    def _parse_additive(self) -> SyntaxNode:
        return self._parse_arithmetic(frozenset({"+", "-"}), self._parse_multiplicative)

    def _parse_multiplicative(self) -> SyntaxNode:
        return self._parse_arithmetic(frozenset({"*", "/", "%"}), self._parse_unary)

    def _parse_arithmetic(self, operators: frozenset[str], parse_operand: Callable[[], SyntaxNode]) -> SyntaxNode:
        """A left-associative chain of the ``operators`` of one precedence: one ``arithmetic`` node of its operands."""
        operands = [parse_operand()]
        between: list[Token] = []
        while self._peek().kind == "op" and self._peek().text in operators:
            between.append(self._next())
            operands.append(parse_operand())
        return operands[0] if len(operands) == 1 else SyntaxNode("arithmetic", tuple(operands), toks=tuple(between))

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
        """A term with its path steps; ``E?`` is ``try E``, as jq defines it."""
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
                node = SyntaxNode("try", (node,))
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
        name, stages = self._parse_binding_pattern()
        self._expect_op("(")
        init = self.parse_pipe()
        self._expect_op(";")
        parts = [source, init, _bound(stages, self.parse_pipe())]
        if which == "foreach" and self._at_op(";"):
            self._next()
            parts.append(_bound(stages, self.parse_pipe()))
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
        kind = self._functions.get(f"{tok.text}/{len(args)}", "call")
        inline = kind == "call" and self._inline_builtins
        definition = _DEFINED_BUILTINS.get(f"{tok.text}/{len(args)}") if inline else None
        if definition is not None:
            return definition(args)
        return SyntaxNode(kind, tuple(args), name=tok.text)

    def _parse_string(self, tok: Token, name: str = "") -> SyntaxNode:
        """A string term; its interpolations are parsed in the scope the string stands in."""
        interpolations = tuple(self._parse_interpolation(program) for program in tok.interpolations)
        return SyntaxNode("string", interpolations, name=name, toks=(tok,))

    def _parse_interpolation(self, tokens: Sequence[Token]) -> SyntaxNode:
        """An interpolation's own tokens, parsed as a whole program with this parser's bindings."""
        outer = self._toks, self._i
        self._toks, self._i = tokens, 0
        node = self.parse_program()
        self._toks, self._i = outer
        return node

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
            return SyntaxNode("entry", (var,), name=tok.text)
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
            return SyntaxNode("entry", (self._parse_object_value(),), name=tok.text)
        if tok.text == "__loc__":
            raise UnboundedProgramError("'__loc__' without '$'")
        return SyntaxNode("entry", (SyntaxNode("key", (SyntaxNode("identity"),), name=tok.text),), name=tok.text)

    def _parse_string_entry(self, tok: Token) -> SyntaxNode:
        key = self._parse_string(tok)
        literal = literal_string(tok)
        if self._at_op(":"):
            self._next()
            return SyntaxNode("entry", (key, self._parse_object_value()), name=literal or "")
        if literal is not None:
            return SyntaxNode("entry", (SyntaxNode("key", (SyntaxNode("identity"),), name=literal),), name=literal)
        return SyntaxNode("entry", (key, SyntaxNode("dynamic_index", (SyntaxNode("identity"), key))))

    def _parse_object_value(self) -> SyntaxNode:
        stages = [self._parse_alternative()]
        while self._at_op("|"):
            self._next()
            stages.append(self._parse_alternative())
        if self._at("kw", "as"):
            raise UnboundedProgramError("a binding inside an object value")
        return _joined("pipe", stages)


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


def _joined(kind: str, parts: list[SyntaxNode], name: str = "") -> SyntaxNode:
    """The ``kind`` node of ``parts``, or the one part alone."""
    return parts[0] if len(parts) == 1 else SyntaxNode(kind, tuple(parts), name=name)


def _select(args: Sequence[SyntaxNode]) -> SyntaxNode:
    """``select(f)``, as jq defines it: ``def select(f): if f then . else empty end;``."""
    return SyntaxNode("if", (args[0], SyntaxNode("identity")), extra=((SyntaxNode("call", name="empty"),),))


_DEFINED_BUILTINS: Final[dict[str, Callable[[Sequence[SyntaxNode]], SyntaxNode]]] = {"select/1": _select}
"""The builtins, by ``name/arity``, that jq defines in jq by a body of the subset: each builds that body around the
call's arguments, which it applies to its own input as jq applies a filter parameter."""


def _bound(stages: tuple[SyntaxNode, ...], body: SyntaxNode) -> SyntaxNode:
    """``body`` run after the binding ``stages``: a fold's update or extract, with its pattern's variables bound."""
    return SyntaxNode("pipe", (*stages, body)) if stages else body


def _comma_numbers(node: SyntaxNode) -> list[str] | None:
    """The number literals a comma of number literals (``1, 2``) yields, in order; ``None`` for any other node."""
    if node.kind == "number":
        return [node.name]
    if node.kind != "comma":
        return None
    numbers: list[str] = []
    for child in node.children:
        found = _comma_numbers(child)
        if found is None:
            return None
        numbers += found
    return numbers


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
    """The constant value when ``known`` (a number as the exact ``Decimal`` its text spells), else ``None``."""


def literal_value(node: SyntaxNode) -> JqLiteral | None:
    r"""The scalar literal ``node`` is, or ``None`` when it is no scalar literal.

    A string carrying ``\(...)`` interpolation, or a format string (``@base64 "…"``), is a string whose value is
    not a constant (``known`` is false), so the enum-membership check never decides on it. ``null`` is a presence
    test, never an enum member check, so it is not ``known`` either.
    """
    if node.kind == "number":
        return JqLiteral("number", node.name, True, Decimal(node.name))
    if node.kind == "literal" and node.name in ("true", "false"):
        return JqLiteral("boolean", node.name, True, node.name == "true")
    if node.kind == "literal" and node.name == "null":
        return JqLiteral("null", node.name, False, None)
    if node.kind == "string":
        tok = node.toks[0]
        value = None if node.name else literal_string(tok)
        return JqLiteral("string", f"{node.name} {tok.text}" if node.name else tok.text, value is not None, value)
    return None
