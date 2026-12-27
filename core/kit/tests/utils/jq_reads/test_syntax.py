"""The jq lexer and parser: the token stream of each production, the reason each unreadable text is refused, and the
syntax nodes the read analysis decides on."""

import pytest

from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError
from tai42_kit.utils.data.jq_reads.syntax import JqLiteral, JqParser, literal_value
from tai42_kit.utils.data.jq_reads.syntax_node import SyntaxNode, path_ends, walk
from tai42_kit.utils.data.jq_reads.tokens import Token, tokenize

type _Stream = list[tuple[object, ...]]


def _stream(tokens: list[Token] | tuple[Token, ...]) -> _Stream:
    """``tokens`` as plain tuples without the closing ``eof``; a string carries its segments and nested streams."""
    out: _Stream = []
    for tok in tokens:
        if tok.kind == "eof":
            continue
        if tok.kind == "str":
            out.append(("str", tok.text, tok.segments, tuple(_stream(inner) for inner in tok.interpolations)))
        else:
            out.append((tok.kind, tok.text))
    return out


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(".data.k", [("field", "data"), ("field", "k")], id="field-path"),
        pytest.param('.data."k"', [("field", "data"), ("dot", "."), ("str", '"k"', ("k",), ())], id="quoted-field"),
        pytest.param(
            '.data["k"]',
            [("field", "data"), ("op", "["), ("str", '"k"', ("k",), ()), ("op", "]")],
            id="bracket-key",
        ),
        pytest.param(".data[0]", [("field", "data"), ("op", "["), ("num", "0"), ("op", "]")], id="index"),
        pytest.param(".data[]", [("field", "data"), ("op", "["), ("op", "]")], id="iterate"),
        pytest.param("..", [("dotdot", "..")], id="dotdot"),
        pytest.param(".", [("dot", ".")], id="dot"),
        pytest.param("..5", [("dotdot", ".."), ("num", "5")], id="dotdot-then-number"),
        pytest.param(
            ".5e3 + 1.e2 + 10E-2",
            [("num", ".5e3"), ("op", "+"), ("num", "1.e2"), ("op", "+"), ("num", "10E-2")],
            id="numbers",
        ),
        pytest.param("$x.s.f", [("var", "x"), ("field", "s"), ("field", "f")], id="variable-path"),
        pytest.param(
            ". as $r | $r.data.a",
            [("dot", "."), ("kw", "as"), ("var", "r"), ("op", "|"), ("var", "r"), ("field", "data"), ("field", "a")],
            id="binding",
        ),
        pytest.param(
            "try .data.a catch .",
            [("kw", "try"), ("field", "data"), ("field", "a"), ("kw", "catch"), ("dot", ".")],
            id="try-catch",
        ),
        pytest.param(
            "reduce .data.a[] as $x (0; . + $x)",
            [
                ("kw", "reduce"),
                ("field", "data"),
                ("field", "a"),
                ("op", "["),
                ("op", "]"),
                ("kw", "as"),
                ("var", "x"),
                ("op", "("),
                ("num", "0"),
                ("op", ";"),
                ("dot", "."),
                ("op", "+"),
                ("var", "x"),
                ("op", ")"),
            ],
            id="reduce",
        ),
        pytest.param(
            '"value \\(.data.a)"',
            [("str", '"value \\(.data.a)"', ("value ", ""), ([("field", "data"), ("field", "a")],))],
            id="interpolation",
        ),
        pytest.param(
            '@base64 "\\(.bounds.k)"',
            [("fmt", "base64"), ("str", '"\\(.bounds.k)"', ("", ""), ([("field", "bounds"), ("field", "k")],))],
            id="format-and-interpolation",
        ),
        pytest.param("{data}", [("op", "{"), ("ident", "data"), ("op", "}")], id="object-shorthand"),
        pytest.param("# .data.hidden\n.data.a", [("field", "data"), ("field", "a")], id="comment"),
        pytest.param(
            '.data["a\\"b"]',
            [("field", "data"), ("op", "["), ("str", '"a\\"b"', ('a\\"b',), ()), ("op", "]")],
            id="escaped-quote",
        ),
        pytest.param(
            '.data["k\\u0041"]',
            [("field", "data"), ("op", "["), ("str", '"k\\u0041"', ("k\\u0041",), ()), ("op", "]")],
            id="unicode-escape",
        ),
        pytest.param(
            '.data."k\\(1)"',
            [("field", "data"), ("dot", "."), ("str", '"k\\(1)"', ("k", ""), ([("num", "1")],))],
            id="interpolated-key",
        ),
        pytest.param(
            ".data[.bounds.a:.bounds.b]",
            [
                ("field", "data"),
                ("op", "["),
                ("field", "bounds"),
                ("field", "a"),
                ("op", ":"),
                ("field", "bounds"),
                ("field", "b"),
                ("op", "]"),
            ],
            id="slice",
        ),
        pytest.param(
            '"a\\(.b + "c\\(.d)" | "(")e"',
            [
                (
                    "str",
                    '"a\\(.b + "c\\(.d)" | "(")e"',
                    ("a", "e"),
                    (
                        [
                            ("field", "b"),
                            ("op", "+"),
                            ("str", '"c\\(.d)"', ("c", ""), ([("field", "d")],)),
                            ("op", "|"),
                            ("str", '"("', ("(",), ()),
                        ],
                    ),
                )
            ],
            id="nested-interpolation",
        ),
        pytest.param(
            "a?//b //= c |= d != e <= f >= g == h :: i",
            [
                ("ident", "a"),
                ("op", "?//"),
                ("ident", "b"),
                ("op", "//="),
                ("ident", "c"),
                ("op", "|="),
                ("ident", "d"),
                ("op", "!="),
                ("ident", "e"),
                ("op", "<="),
                ("ident", "f"),
                ("op", ">="),
                ("ident", "g"),
                ("op", "=="),
                ("ident", "h"),
                ("op", "::"),
                ("ident", "i"),
            ],
            id="operators-longest-first",
        ),
        pytest.param(
            "def f($a): $a + 1; f(2)",
            [
                ("kw", "def"),
                ("ident", "f"),
                ("op", "("),
                ("var", "a"),
                ("op", ")"),
                ("op", ":"),
                ("var", "a"),
                ("op", "+"),
                ("num", "1"),
                ("op", ";"),
                ("ident", "f"),
                ("op", "("),
                ("num", "2"),
                ("op", ")"),
            ],
            id="def",
        ),
        pytest.param("1abc", [("num", "1"), ("ident", "abc")], id="number-then-ident"),
        pytest.param("$__loc__", [("var", "__loc__")], id="location"),
        pytest.param(
            "if . then 1 elif . then 2 else 3 end",
            [
                ("kw", "if"),
                ("dot", "."),
                ("kw", "then"),
                ("num", "1"),
                ("kw", "elif"),
                ("dot", "."),
                ("kw", "then"),
                ("num", "2"),
                ("kw", "else"),
                ("num", "3"),
                ("kw", "end"),
            ],
            id="if-elif",
        ),
        pytest.param("\t.a\r\n.b  # c\n", [("field", "a"), ("field", "b")], id="blank-space"),
        pytest.param("1 # a\r\n+ 2", [("num", "1"), ("op", "+"), ("num", "2")], id="comment-ended-by-crlf"),
        pytest.param("1 # a\r2\n+ 3", [("num", "1"), ("op", "+"), ("num", "3")], id="carriage-return-in-comment"),
        pytest.param('"\\\\"', [("str", '"\\\\"', ("\\\\",), ())], id="escaped-backslash"),
        pytest.param("", [], id="empty"),
    ],
)
def test_token_stream(text: str, expected: _Stream) -> None:
    tokens = tokenize(text)
    assert tokens[-1] == Token("eof", "")
    assert _stream(tokens) == expected


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        pytest.param("$", "a '$' without a variable name", id="bare-dollar"),
        pytest.param("@", "an '@' without a format name", id="bare-at"),
        pytest.param("$ x", "a '$' without a variable name", id="dollar-then-blank"),
        pytest.param('"\\(# c\n1)"', "a comment inside a string interpolation", id="comment-in-interpolation"),
        pytest.param('"\\(1', "an unterminated string interpolation", id="unterminated-interpolation"),
        pytest.param('"open', "an unterminated string", id="unterminated-string"),
        pytest.param('"a\\', "an unterminated string", id="escape-at-end"),
        pytest.param("1 # note \\\n + 2", "a comment continued onto the next line", id="continued-comment"),
        pytest.param("1 # a \\\r\n2", "a comment continued onto the next line", id="comment-continued-over-crlf"),
        pytest.param(".a ` 1", "an unrecognised character '`'", id="backtick"),
        pytest.param("é", "an unrecognised character 'é'", id="non-ascii"),
        pytest.param("\x0c", "an unrecognised character '\\x0c'", id="form-feed"),
        pytest.param('"\\(1 ` 2)"', "an unrecognised character '`'", id="unrecognised-in-interpolation"),
        pytest.param('"\\("x\\(`)")"', "an unrecognised character '`'", id="unrecognised-in-nested-interpolation"),
    ],
)
def test_unreadable_text_is_refused(text: str, reason: str) -> None:
    with pytest.raises(UnboundedProgramError) as caught:
        tokenize(text)
    assert caught.value.reason == reason


def _parse(text: str) -> SyntaxNode:
    return JqParser(tokenize(text)).parse_program()


@pytest.mark.parametrize("op", ["==", "!=", "<", "<=", ">", ">="])
def test_a_comparison_carries_its_operator(op: str) -> None:
    node = _parse(f".a {op} 1")
    assert (node.kind, node.name) == ("compare", op)


@pytest.mark.parametrize(
    ("text", "key"),
    [
        pytest.param("{ask: $row}", "ask", id="word-key"),
        pytest.param("{ask}", "ask", id="word-shorthand"),
        pytest.param("{if: 1}", "if", id="keyword-key"),
        pytest.param('{"ask": $row}', "ask", id="string-key"),
        pytest.param('{"ask"}', "ask", id="string-shorthand"),
        pytest.param('{"\\(.k)": 1}', "", id="interpolated-key"),
        pytest.param("{(.k): 1}", "", id="computed-key"),
        pytest.param("{$row}", "row", id="variable-shorthand"),
        pytest.param("{$row: 1}", "", id="variable-key"),
    ],
)
def test_an_object_entry_carries_its_constant_key(text: str, key: str) -> None:
    (entry,) = next(node for node in walk(_parse(f". as $row | {text}")) if node.kind == "object").children
    assert (entry.kind, entry.name) == ("entry", key)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("5", JqLiteral("number", "5", True, 5.0), id="number"),
        pytest.param("-2.5", JqLiteral("number", "-2.5", True, -2.5), id="negative-number"),
        pytest.param('"x"', JqLiteral("string", '"x"', True, "x"), id="string"),
        pytest.param('"\\(.a)"', JqLiteral("string", '"\\(.a)"', False, None), id="interpolated-string"),
        pytest.param('@base64 "x"', JqLiteral("string", '@base64 "x"', False, None), id="format-string"),
        pytest.param("true", JqLiteral("boolean", "true", True, True), id="true"),
        pytest.param("null", JqLiteral("null", "null", False, None), id="null"),
        pytest.param(".a", None, id="not-a-literal"),
    ],
)
def test_a_scalar_literal_carries_its_text(text: str, expected: JqLiteral | None) -> None:
    assert literal_value(_parse(text)) == expected


@pytest.mark.parametrize("text", [".a?", "[..]?", ".a[]?", "(1, 2)?"])
def test_a_term_with_a_question_mark_is_its_try(text: str) -> None:
    assert _parse(text) == _parse(f"try {text.removesuffix('?')}")


def test_a_path_goes_on_from_a_term_with_a_question_mark() -> None:
    node = _parse(".a?.b")
    assert (node.kind, node.name, node.children[0].kind) == ("key", "b", "try")


def test_an_assignment_binds_tighter_than_the_alternative() -> None:
    node = _parse(".a = 1 // 2")
    assert node.kind == "alt"
    assign, fallback = node.children
    assert (assign.kind, assign.name, fallback.kind) == ("assign", "=", "number")


@pytest.mark.parametrize("op", ["=", "|=", "+=", "-=", "*=", "/=", "%=", "//="])
def test_an_assignment_carries_its_operator(op: str) -> None:
    node = _parse(f".a {op} .b")
    assert (node.kind, node.name) == ("assign", op)


def _binding_pipe(node: SyntaxNode) -> tuple[str, str]:
    """The source and the last stage of ``node``, a pipe opened by an ``as`` stage, as their kinds."""
    assert node.kind == "pipe"
    binding, *_, body = node.children
    assert binding.kind == "as"
    return binding.children[0].kind, body.kind


@pytest.mark.parametrize(
    ("text", "source"),
    [
        pytest.param(".a // .b as $x | $x.c", "alt", id="alternative"),
        pytest.param(".a + .b as $x | $x.c", "arithmetic", id="additive"),
        pytest.param(".a * .b[0] as $x | $x.c", "arithmetic", id="multiplicative"),
        pytest.param(".a == .b as $x | $x.c", "compare", id="comparison"),
        pytest.param(".a and .b as $x | $x.c", "consume_op", id="and"),
        pytest.param(".a |= .b as $x | $x.c", "assign", id="assignment"),
        pytest.param("-.a as $x | $x.c", "consume_op", id="unary-minus"),
        pytest.param("try .a as $x | $x.c", "try", id="try"),
    ],
)
def test_the_source_of_a_binding_is_everything_tighter_than_a_comma(text: str, source: str) -> None:
    """``A op B as $x | REST`` is ``(A op B) as $x | REST``."""
    assert _binding_pipe(_parse(text)) == (source, "key")


def test_a_binding_after_a_comma_takes_its_last_operand() -> None:
    node = _parse(".a, .b as $x | $x.c")
    assert node.kind == "comma"
    assert _binding_pipe(node.children[-1]) == ("key", "key")


def test_a_binding_that_opens_a_stage_binds_for_the_stages_after_it_in_the_same_pipe() -> None:
    node = _parse(".a as $x | (.b) as $y | $x, $y")
    assert [stage.kind for stage in node.children] == ["as", "as", "comma"]


def test_the_source_of_a_fold_is_everything_tighter_than_a_comma() -> None:
    node = _parse("reduce .a + 1 as $x (0; .)")
    assert node.children[0].kind == "arithmetic"


@pytest.mark.parametrize(
    ("text", "names"),
    [
        (".a.b", ["b"]),
        ("(.a | .b)", ["b"]),
        ("(.a, .b)", ["a", "b"]),
        ("if .ok then .a else .b end", ["a", "b"]),
        ("if .ok then .a elif .no then .b else .c end", ["a", "b", "c"]),
        ("if .ok then .a end", ["a"]),
        ("(.a // .b)", ["b"]),
        ("try .a catch .b", ["a"]),
        (".a?", ["a"]),
        ("(.a as $v | .b)", ["b"]),
        ("(.a | select(. > 1))", []),
        (".a[0]", []),
        (".a[]", []),
        (".[$k]", []),
        ("f", []),
        ('getpath(["a"])', []),
        ("..", []),
        (".", []),
    ],
)
def test_path_ends_names_the_key_steps_that_end_each_path(text: str, names: list[str]) -> None:
    assert [end.name for end in path_ends(_parse(text))] == names
