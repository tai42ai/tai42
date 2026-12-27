"""What a condition tells the parts it guards: a test of a variable or of the input narrows that value, whatever reads
reached it, and values the program knows (its literals, passed on as they are) decide a comparison or a condition."""

import pytest

from tai42_kit.utils.data.jq_reads import ReadSet, parse

from ._paths import FIELDS, paths


def _read_set(text: str) -> ReadSet:
    reads = parse(text).analyse(FIELDS)
    assert reads.fallback_reason is None
    return reads


# A ``null`` or an object, reached by no read path: a test narrows the value itself, its variable or the input it is.
_VALUE = "(if .left.c then null else {z: .left.a} end)"
# Yields ``$t`` where the value it is given may be ``null``, and nothing where a test has ruled ``null`` out.
_IF_NULL = "if . == null then $t else 0 end"


def _reaches(text: str) -> bool:
    """Whether a run may take the part of ``text`` that yields ``$t``: the program's result then reads it whole."""
    return "$t" in paths(_read_set(text))


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(f"{_VALUE} as $x | ($x != null) and ($x | {_IF_NULL})", id="variable-and"),
        pytest.param(f"{_VALUE} as $x | ($x == null) or ($x | {_IF_NULL})", id="variable-or"),
        pytest.param(f"{_VALUE} as $x | if $x != null then ($x | {_IF_NULL}) else 0 end", id="variable-if"),
        pytest.param(f"{_VALUE} as $x | if $x == null then 0 else ($x | {_IF_NULL}) end", id="variable-else"),
        pytest.param(f"{_VALUE} as $x | if $x then ($x | {_IF_NULL}) else 0 end", id="variable-truthiness"),
        pytest.param(
            f'{_VALUE} as $x | if ($x | type) == "object" then ($x | {_IF_NULL}) else 0 end', id="variable-type"
        ),
        pytest.param(f"{_VALUE} as $x | def g: $x | {_IF_NULL}; if $x != null then g else 0 end", id="captured-by-def"),
        pytest.param(f"{_VALUE} | (. != null) and ({_IF_NULL})", id="input-and"),
        pytest.param(f"{_VALUE} | if . == null then 0 else ({_IF_NULL}) end", id="input-else"),
        pytest.param(f'{_VALUE} | if type == "object" then ({_IF_NULL}) else 0 end', id="input-type"),
        pytest.param(f"{_VALUE} | if not then 0 else ({_IF_NULL}) end", id="input-not"),
    ],
)
def test_a_test_of_a_variable_or_of_the_input_narrows_it_whatever_reads_reached_it(text: str) -> None:
    assert not _reaches(text)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(
            f"{_VALUE} as $x | if $x != null then 0 else ($x | {_IF_NULL}) end", id="the-part-the-test-leaves-it-in"
        ),
        pytest.param(
            f"{_VALUE} as $x | if $x != null then ({_VALUE} as $x | $x | {_IF_NULL}) else 0 end", id="another-binding"
        ),
        pytest.param(
            f". as $d | {_VALUE} | if . != null then ($d | {_VALUE} | {_IF_NULL}) else 0 end", id="another-input"
        ),
        pytest.param(
            f". as $d | {_VALUE} | if (($d | {_VALUE}) | . != null) then ({_IF_NULL}) else 0 end",
            id="a-stage-inside-the-condition",
        ),
        pytest.param(f"{_VALUE} as $x | ($x != null), ($x | {_IF_NULL})", id="past-the-condition"),
    ],
)
def test_a_test_narrows_only_the_value_it_tests_where_it_guards(text: str) -> None:
    assert _reaches(text)


@pytest.mark.parametrize(("argument", "reached"), [('"a"', False), ('"b"', True), ('"c"', False)])
def test_known_arguments_decide_the_arm_each_call_of_a_def_takes(argument: str, reached: bool) -> None:
    text = 'def t($f; $v): if $f == "a" then 0 elif $f == "b" then $v else null end;'
    assert _reaches(f"{text} t({argument}; $t)") is reached


@pytest.mark.parametrize(
    ("text", "reached"),
    [
        pytest.param("def f($b): if $b then 1 else $t end; f(true)", False, id="true-condition"),
        pytest.param("def f($b): if $b then 1 else $t end; f(false)", True, id="false-condition"),
        pytest.param("def f($n): if $n == 1 then 1 else $t end; f(1)", False, id="equal-numbers"),
        pytest.param("def f($n): if $n == 1 then 1 else $t end; f(2)", True, id="unequal-numbers"),
        pytest.param('def f($v): if $v == "x" then $t else 1 end; f(1)', False, id="other-categories"),
        pytest.param('def f($v): if $v != "x" then $t else 1 end; f("x")', False, id="not-equal"),
        pytest.param('"a" as $k | if $k == "a" then 1 else $t end', False, id="bound-literal"),
        pytest.param("def f($v): if $v == 1 then 1 else $t end; f(.left.a)", True, id="read-is-not-known"),
    ],
)
def test_a_known_value_decides_a_comparison_and_a_condition(text: str, reached: bool) -> None:
    assert _reaches(text) is reached


@pytest.mark.parametrize(
    "guard",
    [
        pytest.param('if $x == null then error("none") else . end', id="error-arm"),
        pytest.param("if $x == null then empty else . end", id="empty-arm"),
        pytest.param("if $x != null then . else error end", id="bare-error-else"),
        pytest.param('if $x == null then error("none") else . end | $x.z as $y', id="past-a-binding"),
        pytest.param('if $x == null then error("none") elif $x == 1 then . else . end', id="every-arm-past-the-test"),
        # jq defines ``def select(f): if f then . else empty end;``: past it, ``f`` held.
        pytest.param("select($x != null)", id="select"),
        pytest.param("select($x) | $x.z as $y", id="select-past-a-binding"),
    ],
)
def test_a_stage_that_yields_only_where_a_test_holds_narrows_the_stages_after_it(guard: str) -> None:
    assert not _reaches(f"{_VALUE} as $x | {guard} | $x | {_IF_NULL}")


@pytest.mark.parametrize(
    "guard", ['if $x == null then error("none") else . end', "select($x != null)"], ids=["if", "select"]
)
def test_a_stage_no_run_passes_leaves_nothing_to_read(guard: str) -> None:
    assert paths(_read_set(f"null as $x | {guard} | .right")) == set()


@pytest.mark.parametrize(
    "stage",
    [
        pytest.param("select($x != null)", id="select"),
        pytest.param("if $x == null then empty else . end", id="if"),
    ],
)
def test_a_guard_stage_inside_a_condition_narrows_the_stages_after_it(stage: str) -> None:
    text = f"{_VALUE} as $x | if ({stage} | $x | {_IF_NULL}) then 1 else 0 end"
    assert not _reaches(text)


def test_a_guard_stage_inside_a_condition_guards_its_branches() -> None:
    text = f"{_VALUE} as $x | if (select($x != null) | true) then ($x | {_IF_NULL}) else 0 end"
    assert not _reaches(text)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("if $x == null then 0 else . end | $x", id="every-arm-yields"),
        pytest.param('if $x == null then . else error("x") end | $x', id="the-null-arm"),
        pytest.param("(if $x == null then empty else . end), $x", id="not-a-stage"),
        pytest.param("select($x == null) | $x", id="select-the-null-arm"),
        pytest.param("select($x != null), $x", id="select-not-a-stage"),
        pytest.param("def select(f): .; select($x != null) | $x", id="a-def-of-that-name"),
    ],
)
def test_a_stage_narrows_the_stages_after_it_only_by_the_arms_that_yield(text: str) -> None:
    assert _reaches(f"{_VALUE} as $x | ({text}) | {_IF_NULL}")


@pytest.mark.parametrize(
    ("select", "definition"),
    [
        pytest.param(".left | select(.a) | .b", ".left | if .a then . else empty end | .b", id="input"),
        pytest.param(
            f"{_VALUE} as $x | select($x != null) | $x | {_IF_NULL}",
            f"{_VALUE} as $x | if $x != null then . else empty end | $x | {_IF_NULL}",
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
def test_select_reads_as_its_definition(select: str, definition: str) -> None:
    assert _read_set(select) == _read_set(definition)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(".left | map(.a)", {"left"}, id="filter-argument"),
        pytest.param("[.left.a[] | .k]", {"left.a"}, id="iteration"),
        pytest.param(".left | if .a then .b else empty end", {"left.a", "left.b"}, id="guard-last"),
        pytest.param(".left.a[] | if .k then . else empty end | .q", {"left.a"}, id="guard-stage"),
        pytest.param(".right | to_entries", {"right"}, id="builtin"),
    ],
)
def test_the_reads_of_a_program_without_select(text: str, expected: set[str]) -> None:
    assert paths(_read_set(text)) == expected


@pytest.mark.parametrize(
    ("text", "reached"),
    [
        pytest.param('def f($k): if IN($k; "a", "b") then $t else 1 end; f("c")', False, id="no-member"),
        pytest.param('def f($k): if IN($k; "a", "b") then $t else 1 end; f("a")', True, id="a-member"),
        pytest.param('def f($k): if IN($k; "a") then 1 else $t end; f("a")', False, id="always-a-member"),
        pytest.param('def f($k): if ($k | IN("a", "b")) then $t else 1 end; f("c")', False, id="on-the-input"),
        pytest.param('def f($k): if IN($k; "a", "b") | not then 1 else $t end; f("c")', False, id="not"),
        pytest.param('def f($k): if IN($k; .left.a) then $t else 1 end; f("c")', True, id="members-not-known"),
        pytest.param('def f($k): if IN($k; "b", .left.a) then $t else 1 end; f("a")', True, id="may-be-one"),
    ],
)
def test_known_values_decide_a_membership_test(text: str, reached: bool) -> None:
    assert _reaches(text) is reached


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(
            "def f($n): if $n == 100000000000000000000 then 1 else $t end; f(100000000000000000001)",
            id="long-integers",
        ),
        pytest.param("def f($n): if $n == 1 then 1 else $t end; f(1.000000000000000000001)", id="long-fraction"),
        pytest.param("def f($n): if $n == 1e999 then 1 else $t end; f(1e1000)", id="beyond-the-double-range"),
        pytest.param(
            "def f($k): if IN($k; 100000000000000000000) then 1 else $t end; f(100000000000000000001)",
            id="membership",
        ),
    ],
)
def test_numbers_equal_only_as_doubles_decide_no_comparison(text: str) -> None:
    assert _reaches(text)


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
    assert paths(_read_set(text)) == {"left.b"}


@pytest.mark.parametrize(
    ("text", "reached"),
    [
        pytest.param("def f($n): if $n == 1 then 1 else $t end; f(1.0)", False, id="equal-values"),
        pytest.param("def f($n): if $n == 1e2 then 1 else $t end; f(100)", False, id="exponent"),
        pytest.param("def f($n): if $n == 0.5 then 1 else $t end; f(.5)", False, id="leading-point"),
        pytest.param("def f($n): if $n == 1e1000 then $t else 1 end; f(1)", False, id="unequal-both-ways"),
    ],
)
def test_numbers_decided_alike_exactly_and_as_doubles_decide_a_comparison(text: str, reached: bool) -> None:
    assert _reaches(text) is reached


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
    assert _read_set(text).fields["right"].keys == keys
