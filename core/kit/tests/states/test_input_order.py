"""The input-program order: dependency-first, smallest ready name first, a cycle appended sorted.

One tokenising pass per body finds every ``tjq_<name>`` sibling call; the order equals the
step-by-step selection (checked against it on a 118-program template).
"""

from __future__ import annotations

import random
import re

import pytest
from tai42_contract.states import StateTemplateJq
from tai42_contract.template import TemplatedText

from tai42_kit.compute.testing import one_compute_worker
from tai42_kit.states import template_jq
from tai42_kit.states.template_jq import compile_template_jq, input_order, sibling_prelude
from tai42_kit.utils.data.jq_reads.tokens import Token, tokenize
from tai42_kit.utils.data.jq_util import compile_check

pytestmark = pytest.mark.usefixtures("empty_jq_library")


@pytest.mark.parametrize(
    ("bodies", "expected"),
    [
        ({"a": ".", "b": "."}, ["a", "b"]),
        ({"a": "tjq_b({})", "b": "tjq_c({})", "c": "."}, ["c", "b", "a"]),
        (
            {"top": "tjq_l({}) + tjq_r({})", "l": "tjq_base({})", "r": "tjq_base({})", "base": "1"},
            ["base", "l", "r", "top"],
        ),
        ({"x": "tjq_y({})", "y": "tjq_x({})", "z": "."}, ["z", "x", "y"]),
        ({"a__b": "tjq_c__d({})", "c__d": ".", "a": "tjq_a__b({})"}, ["c__d", "a__b", "a"]),
        ({"a": "tjq_ab({}) | xtjq_b", "ab": ".", "b": "tjq_a({})"}, ["ab", "a", "b"]),
        ({"self": "tjq_self({})"}, ["self"]),
        ({}, []),
    ],
)
def test_hand_written_orders(bodies: dict[str, str], expected: list[str]) -> None:
    assert input_order(bodies) == expected


def _selection_order(bodies: dict[str, str]) -> list[str]:
    """The step-by-step selection: at each step the smallest name whose callees are all emitted."""

    def refers(expr: str, name: str) -> bool:
        return re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", expr) is not None

    names = sorted(bodies)
    deps = {a: {b for b in names if b != a and refers(bodies[a], f"tjq_{b}")} for a in names}
    ordered: list[str] = []
    remaining = set(names)
    while remaining:
        ready = sorted(n for n in remaining if deps[n] <= set(ordered))
        if not ready:
            ordered.extend(sorted(remaining))
            break
        ordered.append(ready[0])
        remaining.discard(ready[0])
    return ordered


def test_a_118_program_template_orders_as_the_step_selection() -> None:
    rng = random.Random(7)
    names = [f"p{i:03d}_{rng.choice('abcxyz')}" for i in range(118)]
    rng.shuffle(names)
    bodies = {}
    for i, name in enumerate(names):
        refs = rng.sample(names[:i], k=min(i, rng.randint(0, 3)))
        bodies[name] = " + ".join(f"tjq_{r}({{}})" for r in refs) or "0"
    order = input_order(bodies)
    assert order == _selection_order(bodies)
    position = {name: i for i, name in enumerate(order)}
    for name, body in bodies.items():
        for callee in re.findall(r"tjq_([A-Za-z0-9_]+)", body):
            assert position[callee] < position[name]


def test_the_sibling_prelude_follows_the_order() -> None:
    bodies = {"a": "tjq_b({})", "b": "1"}
    assert sibling_prelude(bodies, input_order(bodies)) == (
        "def tjq_b($params): 1\n\n; def tjq_a($params): tjq_b({})\n\n; "
    )


@pytest.mark.parametrize(
    "mention",
    [
        pytest.param("1 # used by tjq_total({})", id="comment"),
        pytest.param('"tjq_total({})"', id="string"),
        pytest.param(".tjq_total + {tjq_total: 1}.tjq_total", id="field"),
        pytest.param("def tjq_total(f): f; tjq_total(1)", id="own-def"),
    ],
)
def test_a_name_that_is_no_call_orders_nothing(mention: str) -> None:
    assert input_order({"total": "tjq_zbase({})", "zbase": mention}) == ["zbase", "total"]


def test_a_call_inside_a_string_interpolation_orders_its_program() -> None:
    assert input_order({"a": '"n: \\(tjq_b({}))"', "b": "1"}) == ["b", "a"]


async def test_a_templates_bodies_are_read_for_their_calls_in_a_compute_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies = {"top": "tjq_middle({}) + 7001", "middle": "tjq_base({}) + 7002", "base": "7003"}
    programs = {name: StateTemplateJq(purpose="input", jq=TemplatedText(content=body)) for name, body in bodies.items()}
    read_here: list[str] = []
    compiled: list[str] = []

    def recorded_tokenize(text: str) -> list[Token]:
        read_here.append(text)
        return tokenize(text)

    async def recorded_compile(expression: str, *, prelude: str, variables: tuple[str, ...]) -> None:
        compiled.append(expression)
        await compile_check(expression, prelude=prelude, variables=variables)

    monkeypatch.setattr(template_jq, "tokenize", recorded_tokenize)
    monkeypatch.setattr(template_jq, "compile_check", recorded_compile)
    with one_compute_worker():
        await compile_template_jq(programs, bodies)

    assert compiled == [bodies["base"], bodies["middle"], bodies["top"]]
    assert read_here == []
