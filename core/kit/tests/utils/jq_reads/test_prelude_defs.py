"""The prelude defs a program reaches: the split of a prelude into its defs, the transitive reach, and the refusals."""

import pytest

from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError
from tai42_kit.utils.data.jq_reads.prelude_defs import (
    ReadDefs,
    prelude_definitions,
    reach,
    reached_prelude_defs,
    read_defs,
)
from tai42_kit.utils.data.jq_reads.tokens import tokenize

_PRELUDE = (
    "def pick($key; $at): $index[$key][$at] as $m | {data: ($table[$key])};\n"
    "def base: {};\n"
    "def reader($params): base as $limits | $table.s;\n"
    "def via($params): reader($params) | .p;\n"
    "def record($params): .stage;\n"
    "def inner($params): def g: $current_user; g;\n"
    "def multiline($params):\n  reduce .[] as $x (0; . + $x)\n  | {total: ., run: $run};\n"
    "def unread($params): $iteration;\n"
)


def _reached(text: str, prelude: str = _PRELUDE) -> dict[str, frozenset[str]]:
    """Each reached def's name and the ``$name``s its body names (its header parameters are not part of the body)."""
    return {definition.name: definition.variables for definition in reached_prelude_defs(text, prelude)}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("reader({})", {"reader": {"limits", "table"}, "base": set()}, id="def-and-the-def-it-calls"),
        pytest.param("via({})", {"via": {"params"}, "reader": {"limits", "table"}, "base": set()}, id="transitive"),
        pytest.param('"\\(record({}))"', {"record": set()}, id="interpolation"),
        pytest.param("inner({})", {"inner": {"current_user"}}, id="inner-def"),
        pytest.param("multiline({})", {"multiline": {"x", "run"}}, id="multiline-with-reduce"),
        pytest.param('pick("s"; "t")', {"pick": {"key", "at", "index", "m", "table"}}, id="variable-params"),
        pytest.param(".data.b", {}, id="no-def-reached"),
    ],
)
def test_a_program_reaches_the_defs_it_names_transitively(text: str, expected: dict[str, set[str]]) -> None:
    assert _reached(text) == expected


def test_a_def_reached_twice_is_listed_once_and_the_defs_come_in_prelude_order() -> None:
    reached = reached_prelude_defs("reader({}), via({})", _PRELUDE)
    assert [definition.name for definition in reached] == ["base", "reader", "via"]
    assert [definition.position for definition in reached] == [1, 2, 3]


def test_a_reached_def_carries_its_own_tokens_from_def_through_its_semicolon() -> None:
    (definition,) = reached_prelude_defs("record({})", _PRELUDE)
    assert [(token.kind, token.text) for token in definition.definition] == [
        ("kw", "def"),
        ("ident", "record"),
        ("op", "("),
        ("var", "params"),
        ("op", ")"),
        ("op", ":"),
        ("field", "stage"),
        ("op", ";"),
    ]


def test_an_empty_prelude_reaches_nothing() -> None:
    assert reached_prelude_defs("f({})", "") == ()
    assert reached_prelude_defs("f({})", "  \n") == ()


def test_a_def_is_matched_over_every_arity() -> None:
    prelude = "def f: $a;\ndef f($p): $b;\n"
    assert {frozenset(d.variables) for d in reached_prelude_defs("f", prelude)} == {
        frozenset({"a"}),
        frozenset({"b"}),
    }


@pytest.mark.parametrize(
    ("prelude", "reason"),
    [
        pytest.param("1;\n", "an unexpected '1' (expected 'def') in the prelude", id="not-a-def"),
        pytest.param("def f($params) .a;\n", "an unexpected 'a' (expected ':') in the prelude", id="no-colon"),
        pytest.param("def f($params: .a;\n", "a truncated program (expected ')') in the prelude", id="open-params"),
        pytest.param("def f(a]: 1;\n", "an unexpected ']' (expected ')') in the prelude", id="mismatched-params"),
        pytest.param("def f($params): .a\n", "a truncated program (expected ';') in the prelude", id="open-body"),
        pytest.param("def : .a;\n", "an unexpected ':' (expected a def name) in the prelude", id="no-name"),
        pytest.param("def f($params): .a ` 1;\n", "an unrecognised character '`' in the prelude", id="untokenizable"),
    ],
)
def test_a_prelude_that_is_not_a_run_of_defs_is_refused(prelude: str, reason: str) -> None:
    with pytest.raises(UnboundedProgramError) as exc:
        reached_prelude_defs("f({})", prelude)
    assert exc.value.reason == reason


def test_each_def_carries_its_arity() -> None:
    definitions = prelude_definitions(tokenize("def a: 1;\ndef b(f): f;\ndef c(f; $g; h): 1;"))
    assert [(definition.name, definition.arity) for definition in definitions] == [("a", 0), ("b", 1), ("c", 3)]


def test_reach_follows_onward_names_once_each() -> None:
    edges = {"a": [("a", "b")], "b": [("b", "c"), ("b", "a")], "c": [("c", "")], "d": [("d", "")]}
    reached = reach(["a", "unknown"], edges, lambda item: [item[1]] if item[1] else [])
    assert reached == [("a", "b"), ("b", "c"), ("b", "a"), ("c", "")]


def test_a_text_of_defs_is_read_for_its_tokens_and_the_calls_it_makes() -> None:
    read = read_defs("def f($p): def g: h(1); g | $p | base;")
    assert (read.calls, read.refusal) == (frozenset({"h/1", "base/0"}), None)
    assert list(read.tokens) == tokenize("def f($p): def g: h(1); g | $p | base;")[:-1]


def test_an_empty_text_is_read_as_no_defs() -> None:
    assert read_defs("  \n") == ReadDefs((), frozenset(), None)


def test_a_text_that_goes_on_past_its_defs_is_read_with_the_refusal() -> None:
    read = read_defs("def f: g; h")
    assert (read.calls, read.refusal) == (
        frozenset({"g/0", "h/0"}),
        "an unexpected 'h' (expected 'def') in the prelude",
    )
