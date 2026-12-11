"""The entry of the read analysis: a program parsed with the prelude defs it reaches, and the programs it cannot read,
which read every source whole and name why."""

import time
from collections.abc import Callable

import pytest

from tai42_kit.utils.data.jq_reads import DocumentTyping, ReadSet, SourceReads, parse

_WHOLE = SourceReads(frozenset(), whole=True)


def _read_set(text: str, prelude: str | None = None) -> ReadSet:
    return parse(text, prelude).analyse(DocumentTyping()).reads


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        pytest.param("$", "a '$' without a variable name", id="bare-dollar"),
        pytest.param('.["\\q"]', "a string escape jq and JSON read differently", id="unknown-escape"),
        pytest.param(".a |", "a truncated program (expected an expression)", id="truncated-pipe"),
        pytest.param("{a: 1 as $x | $x}", "a binding inside an object value", id="binding-in-object-value"),
        pytest.param("$ENV.HOME", "'$ENV'", id="env"),
        pytest.param("label $out | 1", "'label'", id="label"),
        pytest.param(". as [$a] | $a", "a destructuring binding", id="destructuring"),
        pytest.param("input", "'input'", id="input"),
        pytest.param('import "m" as m; 1', "'import'", id="import"),
        pytest.param(".a ` 1", "an unrecognised character '`'", id="unrecognised-character"),
    ],
)
def test_outside_the_subset_reads_every_source_whole_and_names_why(text: str, reason: str) -> None:
    analysis = parse(text).analyse(DocumentTyping())
    assert analysis.reads == ReadSet(document=_WHOLE, fields={}, variables={}, fallback_reason=reason)
    assert (analysis.index_failures, analysis.constant_comparisons) == ((), ())


def test_deep_nesting_falls_back_instead_of_raising() -> None:
    assert _read_set("(" * 5000 + "1" + ")" * 5000).fallback_reason == "nesting too deep to analyse"


def test_a_program_past_the_step_budget_reads_every_source_whole_with_its_reason() -> None:
    # Each def doubles the evaluations of a wide body: a short program, a stall without the step budget.
    body = " + ".join(f"(if .c{i} then .a{i} else $x.b{i} end)" for i in range(100))
    chain = " ".join(f"def f{i}: if .c then f{i - 1} else f{i - 1} end;" for i in range(1, 13))
    assert _read_set(f"def f0: {body}; {chain} f12") == ReadSet(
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
def test_a_short_program_whose_alternatives_double_per_stage_reads_every_source_whole_at_once(
    stage: Callable[[int], str],
) -> None:
    # Each stage doubles the alternatives its input carries while adding a few syntax nodes.
    program = " | ".join(stage(i) for i in range(22))
    start = time.perf_counter()
    reads = _read_set(program)
    elapsed = time.perf_counter() - start
    assert reads == ReadSet(
        document=_WHOLE, fields={}, variables={}, fallback_reason="too many evaluation steps to analyse"
    )
    assert elapsed < 2.0


def test_a_program_doubling_calls_of_a_def_with_many_parameters_reads_every_source_whole_at_once() -> None:
    # Each call binds every parameter of ``f``; the chain of ``g`` defs doubles the calls.
    params = "; ".join(f"p{i}" for i in range(1600))
    args = "; ".join(["."] * 1600)
    chain = " ".join(f"def g{i}: g{i - 1} | g{i - 1};" for i in range(1, 16))
    start = time.perf_counter()
    reads = _read_set(f"def f({params}): .; def g0: f({args}); {chain} g15")
    elapsed = time.perf_counter() - start
    assert reads == ReadSet(
        document=_WHOLE, fields={}, variables={}, fallback_reason="too many evaluation steps to analyse"
    )
    assert elapsed < 2.0


def test_a_prelude_def_the_program_calls_is_read_with_the_program() -> None:
    prelude = "def pick($p): .[$p.k] as $v | $y.c;\ndef unused: .unread;\n"
    reads = _read_set('pick({k: "a"}) + .b', prelude)
    assert (reads.document, reads.variables) == (
        SourceReads(frozenset({"b"}), whole=True),
        {"y": SourceReads(frozenset({"c"}), whole=False)},
    )
    reads = _read_set("pick2 + .b", "def pick2: .a + $y.c;\ndef unused: .unread;\n")
    assert reads.document == SourceReads(frozenset({"a", "b"}), whole=False)


def test_a_prelude_defs_own_parameter_is_not_the_outer_variable() -> None:
    reads = _read_set("pick({k: $x.k})", "def pick($x): $x.k;\n")
    assert reads.variables == {"x": SourceReads(frozenset({"k"}), whole=False)}


def test_a_prelude_that_is_not_a_run_of_defs_reads_every_source_whole() -> None:
    assert _read_set(".a", "1;\n") == ReadSet(
        document=_WHOLE, fields={}, variables={}, fallback_reason="an unexpected '1' (expected 'def') in the prelude"
    )
