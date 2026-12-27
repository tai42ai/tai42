"""What the read analysis costs: each part of a program evaluated once, and each refinement sized by its own
condition, never by the conditions before it."""

from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from tai42_kit.utils.data.jq_reads import ReadSet, SourceReads, evaluator, parse
from tai42_kit.utils.data.jq_reads.narrowing import Narrowing, Refinement

_TERMS = 40
_TYPE_TESTS = [f'(.k{i} | type) == "string"' for i in range(_TERMS)]
_NULL_TESTS = [f".k{i} != null" for i in range(_TERMS)]
_BRANCHES = 200
_CHAIN = 300


def _read_set(text: str) -> ReadSet:
    return parse(text).analyse()


def _mixed_junctions(tests: list[str]) -> str:
    text = tests[0]
    for i, test in enumerate(tests[1:]):
        text = f"({text}) {'and' if i % 2 else 'or'} {test}"
    return text


def _elif_chain(branches: int, otherwise: str) -> str:
    arms = " elif ".join(f'(.k{i} | type) == "string" then {i}' for i in range(branches))
    return f"if {arms} {otherwise}end"


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(" and ".join(_NULL_TESTS), id="and-chain"),
        pytest.param(" or ".join(_NULL_TESTS), id="or-chain"),
        pytest.param(f"if {' and '.join(_TYPE_TESTS)} then .k0 else 1 end", id="and-chain-in-if"),
        pytest.param(f"if {' or '.join(_TYPE_TESTS)} then 1 else .k0 end", id="or-chain-in-if"),
        pytest.param(f"if {_mixed_junctions(_TYPE_TESTS)} then .k0 else 1 end", id="mixed-chain-in-if"),
        pytest.param(f"if ({' and '.join(_NULL_TESTS)}) | not then 1 else 2 end", id="negated-chain-in-if"),
    ],
)
def test_a_long_chain_of_conditions_is_evaluated_once_per_part(text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Each term is a handful of syntax nodes, and each junction copies the reads its sides refine: evaluating every
    # part once stays under this budget, evaluating each part again at every junction above it does not.
    monkeypatch.setattr(evaluator, "_STEP_BUDGET", 50 * _TERMS)
    reads = _read_set(text)
    assert reads.fallback_reason is None
    assert reads.document is not None
    assert reads.document.keys == frozenset(f"k{i}" for i in range(_TERMS))


def test_the_refinements_a_long_chain_of_junctions_copies_count_against_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each junction's refinement copies every read the chain before it refines: work that grows with the square of
    # the chain, not with its syntax nodes. Its syntax nodes fit this budget, its refinement copies do not.
    monkeypatch.setattr(evaluator, "_STEP_BUDGET", 50 * _CHAIN)
    chain = " and ".join(f'(.k{i} | type) == "string"' for i in range(_CHAIN))
    assert _read_set(f"if {chain} then .k0 else 1 end") == ReadSet(
        document=SourceReads(frozenset(), whole=True),
        fields={},
        variables={},
        fallback_reason="too many evaluation steps to analyse",
    )


_BRANCH_KEYS = SourceReads.of({f"k{i}": SourceReads(frozenset(), whole=True) for i in range(_BRANCHES)})


@pytest.mark.parametrize(
    ("otherwise", "document"),
    [
        pytest.param("else 0 ", _BRANCH_KEYS, id="with-else"),
        # The input itself is the result where no test holds.
        pytest.param("", SourceReads(frozenset(), whole=True), id="without-else"),
    ],
)
def test_the_refinements_of_a_long_elif_chain_grow_with_its_branches_not_their_square(
    otherwise: str, document: SourceReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each branch tests its own read: refining each part by what the earlier conditions ruled out must not carry the
    # reads of all of them into each later part.
    held = 0
    within = Narrowing.within

    @contextmanager
    def counted(narrowing: Narrowing, refinement: Refinement) -> Iterator[None]:
        nonlocal held
        held += len(refinement.allowed)
        with within(narrowing, refinement):
            yield

    monkeypatch.setattr(evaluator, "_STEP_BUDGET", 20 * _BRANCHES)
    monkeypatch.setattr(Narrowing, "within", counted)
    reads = _read_set(_elif_chain(_BRANCHES, otherwise))
    assert reads.fallback_reason is None
    assert reads.document == document
    assert held <= 3 * _BRANCHES
