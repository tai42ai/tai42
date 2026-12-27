"""What a condition tells the parts it guards: a test of a variable or of the input narrows that value, whatever reads
reached it, and values the program knows (its literals, passed on as they are) decide a comparison or a condition."""

import pytest

from tai42_kit.utils.data.jq_reads import IndexFailure, parse
from tai42_kit.utils.data.jq_reads.facts import Analysis
from tai42_kit.utils.data.jq_reads.paths import ElementStep

from ._panel import Panel


def _analysis(text: str) -> Analysis:
    return parse(text).analyse(Panel())


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("(.left.a // null) as $x | ($x != null) and (([$x[]] | length) > 0)", id="variable-and"),
        pytest.param("(.left.a // null) as $x | ($x == null) or (([$x[]] | length) > 0)", id="variable-or"),
        pytest.param("(.left.a // null) as $x | if $x != null then [$x[]] else 0 end", id="variable-if"),
        pytest.param("(.left.a // null) as $x | if $x == null then 0 else [$x[]] end", id="variable-else"),
        pytest.param("(.left.a // null) as $x | if $x then [$x[]] else 0 end", id="variable-truthiness"),
        pytest.param('(.left.a // null) as $x | if ($x | type) == "array" then [$x[]] else 0 end', id="variable-type"),
        pytest.param("(.left.a // null) as $x | def g: [$x[]]; if $x != null then g else 0 end", id="captured-by-def"),
        pytest.param("(.left.a // null) | (. != null) and (([.[]] | length) > 0)", id="input-and"),
        pytest.param("(.left.a // null) | if . == null then 0 else [.[]] end", id="input-else"),
        pytest.param('(.left.a // null) | if type == "array" then [.[]] else 0 end', id="input-type"),
        pytest.param("(.left.a // null) | if not then 0 else [.[]] end", id="input-not"),
    ],
)
def test_a_test_of_a_variable_or_of_the_input_narrows_it_whatever_reads_reached_it(text: str) -> None:
    # The tested value is a read and a computed ``null``: the test rules the ``null`` out of the part it guards.
    assert _analysis(text).index_failures == ()


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("null as $x | if $x != null then 0 else [$x[]] end", id="the-part-the-test-leaves-it-in"),
        pytest.param(
            "(.left.a // null) as $x | if $x != null then (null as $x | [$x[]]) else 0 end", id="another-binding"
        ),
        pytest.param("(.left.a // null) | if . != null then (null | [.[]]) else 0 end", id="another-input"),
        pytest.param("(.left.a // null) as $x | ($x != null), [$x[]]", id="past-the-condition"),
    ],
)
def test_a_test_narrows_only_the_value_it_tests_where_it_guards(text: str) -> None:
    assert _analysis(text).index_failures == (IndexFailure(None, ElementStep(""), "null"),)


def test_known_arguments_decide_the_arm_each_call_of_a_def_takes() -> None:
    text = (
        'def t($f; $v): if $f == "a" then ($v == true) elif $f == "b" then $v.minor else null end;'
        ' [t("a"; true), t("b"; {minor: 1})]'
    )
    analysis = _analysis(text)
    assert (analysis.index_failures, analysis.constant_comparisons) == ((), ())


def test_a_call_whose_known_arguments_take_a_failing_arm_still_fails() -> None:
    text = 'def t($f; $v): if $f == "a" then 0 elif $f == "b" then $v.minor else null end; t("b"; true)'
    assert _analysis(text).index_failures == (IndexFailure(None, "minor", "boolean"),)


@pytest.mark.parametrize(
    ("text", "fails"),
    [
        pytest.param("def f($b): if $b then 1 else [null[]] end; f(true)", False, id="true-condition"),
        pytest.param("def f($b): if $b then 1 else [null[]] end; f(false)", True, id="false-condition"),
        pytest.param("def f($n): if $n == 1 then 1 else [null[]] end; f(1)", False, id="equal-numbers"),
        pytest.param("def f($n): if $n == 1 then 1 else [null[]] end; f(2)", True, id="unequal-numbers"),
        pytest.param('def f($v): if $v == "x" then [null[]] else 1 end; f(1)', False, id="other-categories"),
        pytest.param('def f($v): if $v != "x" then [null[]] else 1 end; f("x")', False, id="not-equal"),
        pytest.param('"a" as $k | if $k == "a" then 1 else [null[]] end', False, id="bound-literal"),
        pytest.param("def f($v): if $v == 1 then 1 else [null[]] end; f(.left.a)", True, id="read-is-not-known"),
    ],
)
def test_a_known_value_decides_a_comparison_and_a_condition(text: str, fails: bool) -> None:
    failures = _analysis(text).index_failures
    assert failures == ((IndexFailure(None, ElementStep(""), "null"),) if fails else ())


@pytest.mark.parametrize(
    "text",
    [
        pytest.param('(.left.a // null) as $x | if $x == null then error("none") else . end | [$x[]]', id="error-arm"),
        pytest.param("(.left.a // null) as $x | if $x == null then empty else . end | [$x[]]", id="empty-arm"),
        pytest.param("(.left.a // null) as $x | if $x != null then . else error end | [$x[]]", id="bare-error-else"),
        pytest.param(
            '(.left.a // null) as $x | if $x == null then error("none") else . end | $x.k as $y | [$x[]]',
            id="past-a-binding",
        ),
        pytest.param(
            '(.left.a // null) as $x | if $x == null then error("none") elif $x == 1 then . else . end | [$x[]]',
            id="every-arm-past-the-test",
        ),
        pytest.param('null as $x | if $x == null then error("none") else . end | [$x[]]', id="no-run-past-it"),
    ],
)
def test_a_stage_that_yields_only_where_a_test_holds_narrows_the_stages_after_it(text: str) -> None:
    assert _analysis(text).index_failures == ()


_NULL_ELEMENT = IndexFailure(None, ElementStep(""), "null")


@pytest.mark.parametrize(
    ("text", "failures"),
    [
        pytest.param(
            "(.left.a // null) as $x | if $x == null then 0 else . end | [$x[]]",
            (_NULL_ELEMENT,),
            id="every-arm-yields",
        ),
        pytest.param(
            '(.left.a // null) as $x | if $x == null then . else error("x") end | [$x[]]',
            (IndexFailure(("left", "a"), ElementStep(""), "null"), _NULL_ELEMENT),
            id="the-null-arm",
        ),
        pytest.param(
            "(.left.a // null) as $x | (if $x == null then empty else . end), [$x[]]",
            (_NULL_ELEMENT,),
            id="not-a-stage",
        ),
    ],
)
def test_a_stage_narrows_the_stages_after_it_only_by_the_arms_that_yield(
    text: str, failures: tuple[IndexFailure, ...]
) -> None:
    assert _analysis(text).index_failures == failures


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("(.left.a // null) as $x | select($x != null) | [$x[]]", id="variable"),
        pytest.param("(.left.a // null) | select(. != null) | [.[]]", id="input"),
        pytest.param("(.left.a // null) as $x | select($x) | $x.k as $y | [$x[]]", id="past-a-binding"),
        pytest.param("null as $x | select($x != null) | $x.p[]", id="no-run-past-it"),
        pytest.param(
            "(.left.a // null) as $x | if (select($x != null) | [$x[]] | length > 0) then 1 else 0 end",
            id="in-a-condition",
        ),
        pytest.param(
            "(.left.a // null) as $x"
            " | if (if $x == null then empty else . end | [$x[]] | length > 0) then 1 else 0 end",
            id="if-in-a-condition",
        ),
        pytest.param(
            "(.left.a // null) as $x | if (select($x != null) | true) then [$x[]] else 0 end",
            id="condition-guards-its-branches",
        ),
    ],
)
def test_select_narrows_the_stages_after_it_as_its_definition_does(text: str) -> None:
    # jq defines ``def select(f): if f then . else empty end;``: past it, ``f`` held.
    assert _analysis(text).index_failures == ()


@pytest.mark.parametrize(
    ("text", "failures"),
    [
        pytest.param(
            "(.left.a // null) as $x | select($x == null) | [$x[]]",
            (IndexFailure(("left", "a"), ElementStep(""), "null"), _NULL_ELEMENT),
            id="the-null-arm",
        ),
        pytest.param("(.left.a // null) as $x | select($x != null), [$x[]]", (_NULL_ELEMENT,), id="not-a-stage"),
        pytest.param(
            "def select(f): .; (.left.a // null) as $x | select($x != null) | [$x[]]",
            (_NULL_ELEMENT,),
            id="a-def-of-that-name",
        ),
    ],
)
def test_select_narrows_only_where_its_condition_holds(text: str, failures: tuple[IndexFailure, ...]) -> None:
    assert _analysis(text).index_failures == failures


@pytest.mark.parametrize(
    ("select", "definition"),
    [
        pytest.param(".left | select(.a) | .b", ".left | if .a then . else empty end | .b", id="input"),
        pytest.param(
            "(.left.a // null) as $x | select($x != null) | [$x[]]",
            "(.left.a // null) as $x | if $x != null then . else empty end | [$x[]]",
            id="variable",
        ),
        pytest.param(
            "[.left.a[] | select(.k == 1, .q) | .r]",
            "[.left.a[] | if (.k == 1, .q) then . else empty end | .r]",
            id="many-outputs",
        ),
        pytest.param(".right | select(.k)", ".right | if .k then . else empty end", id="last-stage"),
    ],
)
def test_select_reads_and_fails_as_its_definition(select: str, definition: str) -> None:
    assert _analysis(select) == _analysis(definition)


@pytest.mark.parametrize(
    ("text", "left", "right"),
    [
        pytest.param(".left | map(.a)", ((), True), ((), False), id="filter-argument"),
        pytest.param("[.left.a[] | .k]", (("a",), False), ((), False), id="iteration"),
        pytest.param(".left | if .a then .b else empty end", (("a", "b"), False), ((), False), id="guard-last"),
        pytest.param(".left.a[] | if .k then . else empty end | .q", (("a",), False), ((), False), id="guard-stage"),
        pytest.param(".right | to_entries", ((), False), ((), True), id="builtin"),
    ],
)
def test_the_reads_of_a_program_without_select(
    text: str, left: tuple[tuple[str, ...], bool], right: tuple[tuple[str, ...], bool]
) -> None:
    fields = _analysis(text).reads.fields
    assert [(tuple(sorted(fields[name].keys)), fields[name].whole) for name in ("left", "right")] == [left, right]


@pytest.mark.parametrize(
    ("text", "fails"),
    [
        pytest.param('def f($k): if IN($k; "a", "b") then [null[]] else 1 end; f("c")', False, id="no-member"),
        pytest.param('def f($k): if IN($k; "a", "b") then [null[]] else 1 end; f("a")', True, id="a-member"),
        pytest.param('def f($k): if IN($k; "a") then 1 else [null[]] end; f("a")', False, id="always-a-member"),
        pytest.param('def f($k): if ($k | IN("a", "b")) then [null[]] else 1 end; f("c")', False, id="on-the-input"),
        pytest.param('def f($k): if IN($k; "a", "b") | not then 1 else [null[]] end; f("c")', False, id="not"),
        pytest.param('def f($k): if IN($k; .left.a) then [null[]] else 1 end; f("c")', True, id="members-not-known"),
        pytest.param('def f($k): if IN($k; "b", .left.a) then [null[]] else 1 end; f("a")', True, id="may-be-one"),
    ],
)
def test_known_values_decide_a_membership_test(text: str, fails: bool) -> None:
    failures = _analysis(text).index_failures
    assert failures == ((IndexFailure(None, ElementStep(""), "null"),) if fails else ())


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(
            "def f($n): if $n == 100000000000000000000 then 1 else [null[]] end; f(100000000000000000001)",
            id="long-integers",
        ),
        pytest.param("def f($n): if $n == 1 then 1 else [null[]] end; f(1.000000000000000000001)", id="long-fraction"),
        pytest.param("def f($n): if $n == 1e999 then 1 else [null[]] end; f(1e1000)", id="beyond-the-double-range"),
        pytest.param(
            "def f($k): if IN($k; 100000000000000000000) then 1 else [null[]] end; f(100000000000000000001)",
            id="membership",
        ),
    ],
)
def test_numbers_equal_only_as_doubles_decide_no_comparison(text: str) -> None:
    assert _analysis(text).index_failures == (_NULL_ELEMENT,)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(
            "def f($n): .left | select($n != 100000000000000000000) | .b; f(100000000000000000001)", id="def-argument"
        ),
        pytest.param(
            "100000000000000000001 as $n | .left | select($n != 100000000000000000000) | .b", id="bound-literal"
        ),
    ],
)
def test_a_number_comparison_decided_only_as_doubles_keeps_its_branch(text: str) -> None:
    assert _analysis(text).reads.fields["left"].keys == frozenset({"b"})


@pytest.mark.parametrize(
    ("text", "fails"),
    [
        pytest.param("def f($n): if $n == 1 then 1 else [null[]] end; f(1.0)", False, id="equal-values"),
        pytest.param("def f($n): if $n == 1e2 then 1 else [null[]] end; f(100)", False, id="exponent"),
        pytest.param("def f($n): if $n == 0.5 then 1 else [null[]] end; f(.5)", False, id="leading-point"),
        pytest.param("def f($n): if $n == 1e1000 then [null[]] else 1 end; f(1)", False, id="unequal-both-ways"),
    ],
)
def test_numbers_decided_alike_exactly_and_as_doubles_decide_a_comparison(text: str, fails: bool) -> None:
    assert _analysis(text).index_failures == ((_NULL_ELEMENT,) if fails else ())


@pytest.mark.parametrize(
    ("left", "keys"),
    [
        pytest.param(".left.a[] | $d.right.e", {"e", "f"}, id="may-be-empty"),
        pytest.param("$d.right.e", {"e"}, id="always-yields"),
    ],
)
def test_the_left_side_of_an_alternative_tells_of_its_value_only_when_it_always_yields(
    left: str, keys: set[str]
) -> None:
    text = f'. as $d | ({left}) // (select(($d.right.e | type) == "string") | .right.f)'
    assert _analysis(text).reads.fields["right"].keys == keys
