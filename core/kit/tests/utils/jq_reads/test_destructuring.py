"""Destructuring patterns: a program binding a pattern is read as its plain bindings, written out by hand, are read."""

import pytest

from tai42_kit.utils.data.jq_reads import parse
from tai42_kit.utils.data.jq_reads.syntax import JqParser
from tai42_kit.utils.data.jq_reads.syntax_node import SyntaxNode
from tai42_kit.utils.data.jq_reads.tokens import tokenize

from ._paths import FIELDS

# Each pattern program and the same program with its pattern written out as plain bindings in jq's order of
# matching: an array's elements last first, an object's entries in order.
_TWINS = [
    pytest.param(
        ".left.a as [$x, $y] | $x.p, $y.q",
        ".left.a as $t | $t[1] as $y | $t[0] as $x | $x.p, $y.q",
        id="array",
    ),
    pytest.param(
        ".info as {a: $x, b: $y} | $x.p, $y",
        ".info as $t | $t.a as $x | $t.b as $y | $x.p, $y",
        id="object",
    ),
    pytest.param(".info as {$a, $b} | $a.p, $b", ".info as $t | $t.a as $a | $t.b as $b | $a.p, $b", id="shorthand"),
    pytest.param('. as {"meta": $m} | $m.p', ". as $t | $t.meta as $m | $m.p", id="string-key"),
    pytest.param(". as {if: $v} | $v.p", ". as $t | $t.if as $v | $v.p", id="keyword-key"),
    pytest.param(
        '.meta as {"\\(.p)": $v} | $v',
        '.meta as $t | $t[$t | "\\(.p)"] as $v | $v',
        id="interpolated-key",
    ),
    pytest.param('.meta as {@text "p": $v} | $v', '.meta as $t | $t[$t | @text "p"] as $v | $v', id="format-key"),
    pytest.param(".right as {(.f.q): $v} | $v", ".right as $t | $t[$t | .f.q] as $v | $v", id="computed-key"),
    pytest.param(
        ". as {$info: {a: $x}} | $info.b, $x.p",
        ". as $t | $t.info as $info | $info.a as $x | $info.b, $x.p",
        id="variable-and-pattern",
    ),
    pytest.param(
        ". as {left: {a: [$first, {p: $p}]}} | $first.q, $p",
        ". as $t | $t.left as $l | $l.a as $a | $a[1] as $e | $e.p as $p | $a[0] as $first | $first.q, $p",
        id="nested",
    ),
    pytest.param(
        ".info as {a: $x, b: $x} | $x.p",
        ".info as $t | $t.a as $x | $t.b as $other | $x.p",
        id="object-binds-the-entry-matched-first",
    ),
    pytest.param(
        ".left.a as [$x, $x] | if .left.a[1] != null then ($x | if . == null then $free else 0 end) else 0 end",
        ".left.a as $t | $t[1] as $x | $t[0] as $other"
        " | if .left.a[1] != null then ($x | if . == null then $free else 0 end) else 0 end",
        id="array-binds-the-element-matched-first",
    ),
    pytest.param(
        '"b" as $k | .info as {a: $k, ($k): $v} | $v, $k.p',
        '"b" as $k | .info as $t | $t.a as $a | $t[$t | $k] as $v | $a as $k | $v, $k.p',
        id="key-sees-the-outer-variable",
    ),
    pytest.param(".info as {($x.q): $v} | $v", ".info as $t | $t[$t | $x.q] as $v | $v", id="free-variable-in-key"),
    pytest.param("$y as {s: {f: $f}} | $f", "$y as $t | $t.s as $s | $s.f as $f | $f", id="variable-source"),
    pytest.param(
        ".end, .left.c as [$c] | $c.p",
        ".end, .left.c as $t | $t[0] as $c | $c.p",
        id="after-a-comma",
    ),
    pytest.param(
        "reduce .left.a[] as {p: $p} (0; . + $p)",
        "reduce .left.a[] as $t (0; $t.p as $p | . + $p)",
        id="reduce",
    ),
    pytest.param(
        "foreach .left.b[] as {p: $p, q: [$q]} (0; . + $p; [$q, $p.n])",
        "foreach .left.b[] as $t (0; $t.p as $p | $t.q as $u | $u[0] as $q | . + $p;"
        " $t.p as $p | $t.q as $u | $u[0] as $q | [$q, $p.n])",
        id="foreach",
    ),
    pytest.param(
        "def f(g): g as [$a] | $a.p; f(.left.a)",
        "def f(g): g as $t | $t[0] as $a | $a.p; f(.left.a)",
        id="inside-a-def",
    ),
]


@pytest.mark.parametrize(("text", "twin"), _TWINS)
@pytest.mark.parametrize("fields", [FIELDS, None], ids=["fields", "document"])
def test_a_pattern_is_read_as_its_plain_bindings(text: str, twin: str, fields: tuple[str, ...] | None) -> None:
    reads = parse(text).analyse(fields)
    assert reads.fallback_reason is None
    assert reads == parse(twin).analyse(fields)


def test_the_variable_a_destructured_value_is_bound_to_is_one_no_program_can_write() -> None:
    tree = JqParser(tokenize(". as [$a, {b: $c}] | $a, $c")).parse_program()
    fresh = [name for name in _bound_names(tree) if name not in {"a", "c"}]
    assert fresh
    for name in fresh:
        first, after = tokenize(f"${name}")[:2]
        assert not (first.kind == "var" and first.text == name and after.kind == "eof")


def _bound_names(node: SyntaxNode) -> list[str]:
    names = [node.name] if node.kind == "as" else []
    for child in node.children:
        names += _bound_names(child)
    return names
