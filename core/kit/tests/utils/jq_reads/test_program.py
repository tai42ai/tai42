"""The entry of the read analysis: a program parsed with the prelude defs it reaches, and the programs it cannot read,
which read every source whole and name why."""

from collections.abc import Callable

import pytest

from tai42_kit.utils.data.jq_reads import ReadSet, SourceReads, evaluator, parse
from tai42_kit.utils.data.jq_reads.prelude_defs import read_defs
from tai42_kit.utils.data.jq_reads.program import parse_with_defs

from ._paths import FIELDS, paths

_WHOLE = SourceReads(frozenset(), whole=True)
# A budget a stalling program passes in a fraction of a second.
_SMALL_BUDGET = 20_000


def _read_set(text: str, prelude: str | None = None) -> ReadSet:
    return parse(text, prelude).analyse()


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        pytest.param("$", "a '$' without a variable name", id="bare-dollar"),
        pytest.param('.["\\q"]', "a string escape jq and JSON read differently", id="unknown-escape"),
        pytest.param(".a |", "a truncated program (expected an expression)", id="truncated-pipe"),
        pytest.param("{a: 1 as $x | $x}", "a binding inside an object value", id="binding-in-object-value"),
        pytest.param("$ENV.HOME", "'$ENV'", id="env"),
        pytest.param("label $out | 1", "'label'", id="label"),
        pytest.param(". as [$a] ?// $a | $a", "a destructuring alternative '?//'", id="destructuring-alternative"),
        pytest.param(". as [] | 1", "an unexpected ']' (expected a binding pattern)", id="empty-pattern"),
        pytest.param("input", "'input'", id="input"),
        pytest.param('import "m" as m; 1', "'import'", id="import"),
        pytest.param(".a ` 1", "an unrecognised character '`'", id="unrecognised-character"),
    ],
)
def test_outside_the_subset_reads_every_source_whole_and_names_why(text: str, reason: str) -> None:
    assert _read_set(text) == ReadSet(document=_WHOLE, fields={}, variables={}, fallback_reason=reason)


def test_a_program_outside_the_subset_reads_every_field_whole() -> None:
    reads = parse("label $out | 1").analyse(FIELDS)
    assert (reads.document, reads.fields) == (None, {"left": _WHOLE, "right": _WHOLE})


def test_deep_nesting_falls_back_instead_of_raising() -> None:
    assert _read_set("(" * 5000 + "1" + ")" * 5000).fallback_reason == "nesting too deep to analyse"


_LONG = 2000
"""The parts of a long flat program: a run of defs, or a chain of one operator."""


def _document(children: dict[str, SourceReads]) -> ReadSet:
    return ReadSet(document=SourceReads.of(children), fields={}, variables={}, fallback_reason=None)


_KEYS = _document({f"k{i}": _WHOLE for i in range(_LONG)})
_ONE_KEY = _document({"x": _WHOLE})
_STAGES = ".x" + " | ." * _LONG
_STEPS = ".x" + "[0]" * _LONG
# Every key bound, the first alone used.
_BOUND_KEYS = _document({"k0": _WHOLE, **{f"k{i}": SourceReads.of({}) for i in range(1, _LONG)}})
_ARITHMETIC = " ".join(f"{'+-*/%'[i % 5]} .k{i}" for i in range(1, _LONG))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(_STAGES, _ONE_KEY, id="pipe"),
        pytest.param(" | ".join(f".k{i} as $v{i}" for i in range(_LONG)) + " | $v0", _BOUND_KEYS, id="as"),
        pytest.param(", ".join(f".k{i}" for i in range(_LONG)), _KEYS, id="comma"),
        pytest.param(" // ".join(f".k{i}" for i in range(_LONG)), _KEYS, id="alternative"),
        pytest.param(" and ".join(f".k{i} == 1" for i in range(_LONG)), _KEYS, id="and"),
        pytest.param(" or ".join(f".k{i} == 1" for i in range(_LONG)), _KEYS, id="or"),
        pytest.param(f".k0 {_ARITHMETIC}", _KEYS, id="arithmetic"),
        pytest.param(_STEPS, _ONE_KEY, id="path-steps"),
        pytest.param(f".x[{', '.join(str(i) for i in range(_LONG))}]", _ONE_KEY, id="index-list"),
        pytest.param(f"if {_STAGES} then 1 else 2 end", _ONE_KEY, id="pipe-as-condition"),
        pytest.param(f"if {_STAGES} | not then 1 else 2 end", _ONE_KEY, id="negated-pipe-as-condition"),
        pytest.param(f'({_STAGES} | type) == "string"', _ONE_KEY, id="pipe-as-type-operand"),
        pytest.param(f"({_STAGES}) // 1", _ONE_KEY, id="pipe-before-alternative"),
        pytest.param(f"{_STEPS} // 1", _ONE_KEY, id="path-before-alternative"),
    ],
)
def test_a_long_chain_of_one_operator_is_long_not_deep(text: str, expected: ReadSet) -> None:
    assert _read_set(text) == expected


def test_a_path_of_more_keys_than_the_analysis_follows_reads_every_source_whole() -> None:
    assert _read_set(".x" * _LONG) == ReadSet.whole("nesting too deep to analyse")


def test_a_long_run_of_defs_is_long_not_deep() -> None:
    defs = " ".join(f"def d{i}: .k{i};" for i in range(_LONG))
    reads = _read_set(f"{defs} .x")
    assert reads == _ONE_KEY


def test_the_defs_of_a_long_run_bind_without_copying_the_run_before_them(monkeypatch: pytest.MonkeyPatch) -> None:
    # Binding each def costs only that def, and a call costs only its own bindings, never the whole run: the budget is
    # ten steps a def, where a run copied for each def costs a thousand.
    monkeypatch.setattr(evaluator, "_STEP_BUDGET", 10 * _LONG)
    defs = " ".join(f"def d{i}: .k{i};" for i in range(_LONG))
    calls = " + ".join(f"d{i}" for i in range(0, _LONG, 100))
    reads = _read_set(f"{defs} {calls}")
    assert reads == _document({f"k{i}": _WHOLE for i in range(0, _LONG, 100)})


def test_a_long_prelude_of_defs_the_program_reaches_is_long_not_deep() -> None:
    # Each def names the one before it in an inner def it never calls: the program reaches every def, calls one.
    prelude = "".join(f"def d{i}: def unused: d{i - 1}; .k{i};\n" for i in range(1, _LONG))
    reads = _read_set(f"d{_LONG - 1} | .x", f"def d0: .k0;\n{prelude}")
    assert paths(reads) == {f".k{_LONG - 1}.x"}


def test_a_program_past_the_step_budget_reads_every_source_whole_with_its_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each def calls the one before it twice, each call with an argument of its own, so no call repeats another and
    # each def doubles the evaluations of a wide body: a short program, a stall without the step budget.
    monkeypatch.setattr(evaluator, "_STEP_BUDGET", _SMALL_BUDGET)
    body = " + ".join(f"(if .c{i} then .a{i} else $x.b{i} end)" for i in range(100))
    chain = " ".join(f"def f{i}(x): if .c then f{i - 1}(x) else f{i - 1}(x) end;" for i in range(1, 16))
    assert _read_set(f"def f0(x): {body}; {chain} f15(.)") == ReadSet(
        document=_WHOLE, fields={}, variables={}, fallback_reason="too many evaluation steps to analyse"
    )


@pytest.mark.parametrize(
    "stage",
    [
        pytest.param(lambda i: "(if . then .a else .b end)", id="if-two-keys"),
        pytest.param(lambda i: "(.a?, .b?)", id="comma-of-optional-keys"),
        pytest.param(lambda i: f"(if .k{i} then .k{i} else . end)", id="if-walk-down-distinct-keys"),
    ],
)
def test_a_short_program_whose_alternatives_double_per_stage_reads_every_source_whole_past_the_step_budget(
    stage: Callable[[int], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each stage doubles the alternatives its input carries while adding a few syntax nodes.
    monkeypatch.setattr(evaluator, "_STEP_BUDGET", _SMALL_BUDGET)
    program = " | ".join(stage(i) for i in range(22))
    reads = _read_set(program)
    assert reads == ReadSet(
        document=_WHOLE, fields={}, variables={}, fallback_reason="too many evaluation steps to analyse"
    )


def test_a_program_doubling_calls_of_a_def_with_many_parameters_reads_every_source_whole_past_the_step_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each call binds every parameter of ``f``; the chain of ``g`` defs doubles the calls, each call of a ``g`` with an
    # argument of its own, so no call repeats another. The 64 calls pass the budget only by their bindings: without
    # them the program takes under a twentieth of it.
    monkeypatch.setattr(evaluator, "_STEP_BUDGET", _SMALL_BUDGET)
    params = "; ".join(f"p{i}" for i in range(1600))
    args = "; ".join(["."] * 1600)
    chain = " ".join(f"def g{i}(x): g{i - 1}(x) | g{i - 1}(x);" for i in range(1, 7))
    reads = _read_set(f"def f({params}): .; def g0(x): f({args}); {chain} g6(.)")
    assert reads == ReadSet(
        document=_WHOLE, fields={}, variables={}, fallback_reason="too many evaluation steps to analyse"
    )


def test_a_prelude_def_the_program_calls_is_read_with_the_program() -> None:
    prelude = "def pick($p): .[$p.k] as $v | $y.c;\ndef unused: .unread;\n"
    reads = _read_set('pick({k: "a"}) + .b', prelude)
    assert paths(reads) == {".", "$y.c"}
    reads = _read_set("pick2 + .b", "def pick2: .a + $y.c;\ndef unused: .unread;\n")
    assert paths(reads) == {".a", ".b", "$y.c"}


def test_a_prelude_defs_own_parameter_is_not_the_outer_variable() -> None:
    reads = _read_set("pick({k: $x.k})", "def pick($x): $x.k;\n")
    assert paths(reads) == {"$x.k"}


def test_a_prelude_that_is_not_a_run_of_defs_reads_every_source_whole() -> None:
    assert _read_set(".a", "1;\n") == ReadSet(
        document=_WHOLE, fields={}, variables={}, fallback_reason="an unexpected '1' (expected 'def') in the prelude"
    )


@pytest.mark.parametrize(
    ("text", "twin"),
    [
        pytest.param(".left // .right as $x | $x.c", "(.left // .right) as $x | $x.c", id="alternative"),
        pytest.param(".left + .right as $x | $x.a", "(.left + .right) as $x | $x.a", id="additive"),
        pytest.param("try .left as $x | $x.c", "(try .left) as $x | $x.c", id="try"),
    ],
)
def test_the_source_of_a_binding_is_read_as_jq_groups_it(text: str, twin: str) -> None:
    """``A op B as $x | REST`` reads ``A op B`` for ``REST``."""
    reads = parse(text).analyse(FIELDS)
    assert reads.fallback_reason is None
    assert reads == parse(twin).analyse(FIELDS)


@pytest.mark.parametrize(
    ("text", "prelude"),
    [
        pytest.param("tail(.x)", "def last_of: .end; def tail(f): f | last_of | $v;", id="defs-that-call-each-other"),
        pytest.param(".a", "def f: 1; 1", id="a-text-past-its-defs"),
        pytest.param(".a | `", "def f: 1;", id="a-program-that-cannot-be-read"),
    ],
)
def test_a_program_with_its_defs_read_before_reads_as_with_their_text(text: str, prelude: str) -> None:
    assert parse_with_defs(text, [read_defs(prelude)]).analyse() == parse(text, prelude).analyse()
