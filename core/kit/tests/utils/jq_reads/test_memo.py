"""The call memo: a call evaluated again with what an earlier call was evaluated with replays that evaluation, and the
analysis is the one a new evaluation of every call gives."""

import gc
import random
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import pytest

from tai42_kit.utils.data.jq_reads import evaluator, memo, parse
from tai42_kit.utils.data.jq_reads.functions import Argument, Closure
from tai42_kit.utils.data.jq_reads.narrowing import Narrowing
from tai42_kit.utils.data.jq_reads.values import Value

from ._generated_programs import random_prelude, random_program
from ._paths import FIELDS, paths

Body = Callable[[], Value]

_DEFS = [
    "def f: .left.a; .right.b",
    "def f: .a; .left.x | f",
    "def pick(g): .left | g; pick(.k)",
    "def g(kept): kept; def f(kept): g(kept); f(.left.a)",
    "def f: if .k then f else .a end; .left | f",
    "def f: if . then f else . end; .left.a | f",
    ".left as $o | def f: if .done then $o else (.next | f | .a) end; f | .c",
    "def length: .left.n; length",
    "def f: .left.a; def g: f; def f: .right.b; g, f",
    "def f: .left.a; def g: f; (def f: .right.b; def h: f; g, h)",
    "def f: .x; (.left | f), (.left | f), (.right | f)",
    "def f($v): $v.count.x; f(.left.typed), f(.left.typed)",
    'def f: .typed.label == "mid"; (.left | f), (.left | f)',
    "def f: .list[] | .x; (.right | f), (.right | f)",
    "def f($v): $v | .x; f(.left.a), f(.left.a), f(.left.b)",
    "def f(g): g | .x; f(.left.a), f(.left.a)",
    'def f: .left.a | .x; f, (if (.left.a | type) == "string" then f else 0 end)',
    "def e: .left.x[]; [e, e] | .[0] | .y",
    "def c: .left | .k = 1; [c, c] | .[1].z",
    "def f: .left.a[] | .x; def g: f, f; g, g",
    "def f($v): $v.x; def g: f(.left.a), f(.left.a); [g, g]",
]


@contextmanager
def _memo_off() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(memo.CallMemo, "call", lambda self, closure, v, arguments, body: body())
        yield


@contextmanager
def _counting() -> Iterator[list[str]]:
    """Every call the memo is handed, as ``"run"`` when its body is evaluated and ``"replay"`` when it is not."""
    seen: list[str] = []
    call = memo.CallMemo.call

    def counted(self: memo.CallMemo, closure: Closure, v: Value, arguments: tuple[Argument, ...], body: Body) -> Value:
        ran = False

        def run() -> Value:
            nonlocal ran
            ran = True
            return body()

        value = call(self, closure, v, arguments, run)
        seen.append("run" if ran else "replay")
        return value

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(memo.CallMemo, "call", counted)
        yield seen


def _doubling_chain(body: str, depth: int) -> str:
    """``f0`` is ``body``; each next def calls the one before twice."""
    return "; ".join([f"def f0: {body}", *(f"def f{n}: f{n - 1}, f{n - 1}" for n in range(1, depth + 1))])


@contextmanager
def _after_each_call(hook: Callable[[Value], None]) -> Iterator[None]:
    """Hand ``hook`` the value of every call, as the memo in place gives it."""
    call = memo.CallMemo.call

    def hooked(self: memo.CallMemo, closure: Closure, v: Value, arguments: tuple[Argument, ...], body: Body) -> Value:
        value = call(self, closure, v, arguments, body)
        hook(value)
        return value

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(memo.CallMemo, "call", hooked)
        yield


def _assert_memo_changes_nothing(text: str, fields: tuple[str, ...] | None, prelude: str | None = None) -> None:
    reads = parse(text, prelude).analyse(fields)
    with _memo_off():
        assert reads == parse(text, prelude).analyse(fields), (prelude, text)


@pytest.mark.parametrize("text", _DEFS)
@pytest.mark.parametrize("fields", [FIELDS, None], ids=["fields", "document"])
def test_a_program_of_defs_reads_what_a_new_evaluation_of_every_call_gives(
    text: str, fields: tuple[str, ...] | None
) -> None:
    _assert_memo_changes_nothing(text, fields)


def test_generated_programs_read_what_a_new_evaluation_of_every_call_gives() -> None:
    rng = random.Random(20261008)
    with _counting() as seen:
        for _ in range(300):
            _assert_memo_changes_nothing(f"def p: {random_program(rng, 4, ())}; (p | .a), p", FIELDS)
    # The second call replays the first in every program the analysis reads.
    assert seen.count("replay") >= 290


def test_generated_programs_calling_generated_defs_again_read_what_a_new_evaluation_gives() -> None:
    rng = random.Random(20261009)
    with _counting() as seen:
        for _ in range(300):
            prelude, calls = random_prelude(rng)
            first, second = rng.choice(calls), rng.choice(calls)
            text = f"({random_program(rng, 2, ())}) | {first}, ({second} | {first}), {second}, [{first}]"
            _assert_memo_changes_nothing(text, FIELDS, prelude)
    # The corpus replays calls: a call repeated on the same input with the same arguments.
    assert seen.count("replay") >= 300


def test_each_replay_numbers_its_iteration_anew() -> None:
    # ``$b`` is an element of another evaluation of the iteration than ``$a``: the test on ``$a`` rules out no
    # category of ``$b``, so a run may pass both.
    text = (
        'def e: .left.x[]; e as $a | e as $b | select(($a | type) == "number") | select(($b | type) == "string")'
        " | .right.k"
    )
    with _counting() as seen:
        reads = parse(text).analyse(FIELDS)
    assert seen == ["run", "replay"]
    assert paths(reads) == {"left.x", "right.k"}


def test_each_replay_numbers_its_copy_anew() -> None:
    # ``$b`` is another copy than ``$a``: the test on a read off ``$a`` rules out nothing of the read off ``$b``.
    text = (
        "def c: .left | .k = 1; c as $a | c as $b"
        ' | select(($a.z | type) == "number") | select(($b.z | type) == "string") | .right.k'
    )
    with _counting() as seen:
        reads = parse(text).analyse(FIELDS)
    assert seen == ["run", "replay"]
    assert "right.k" in paths(reads)


def test_a_replay_gives_the_value_a_new_evaluation_gives() -> None:
    # Each call numbers an iteration and a copy of its own.
    text = "def f: .left.a[], (.left | .k = 1); [f, f, f] | .[2]"
    values: list[list[Value]] = [[], []]
    for kept, switch in zip(values, (_counting, _memo_off), strict=True):
        with switch(), _after_each_call(kept.append):
            parse(text).analyse(FIELDS)
    assert values[0] == values[1]
    assert len({frozenset(value) for value in values[0]}) == 3


def test_a_replay_is_charged_against_the_step_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    # A call yields 200 alternatives. The program takes about 40000 steps beside its replays, and as many with them.
    body = ", ".join(f".left.k{i}" for i in range(200))
    calls = ", ".join(["f"] * 200)
    text = f"def f: {body}; [{calls}]"
    assert parse(text).analyse(FIELDS).fallback_reason is None
    monkeypatch.setattr(evaluator, "_STEP_BUDGET", 60_000)
    with _counting() as seen:
        reads = parse(text).analyse(FIELDS)
    assert seen[0] == "run"
    assert set(seen[1:]) == {"replay"}
    assert reads.fallback_reason == "too many evaluation steps to analyse"


def test_a_def_made_after_another_is_freed_is_evaluated_anew() -> None:
    # The scope binding ``f`` is dropped once the comma's first part is evaluated, so ``g``'s closure could take the
    # identity ``f``'s had were ``f``'s freed; the memo holds every object its keys name by identity, so it is not.
    call = memo.CallMemo.call
    bodies: list[object] = []
    alive_at_second_call: list[bool] = []

    def collecting(
        self: memo.CallMemo, closure: Closure, v: Value, arguments: tuple[Argument, ...], body: Body
    ) -> Value:
        gc.collect()
        if bodies:
            alive_at_second_call.append(any(isinstance(held, Closure) for held in gc.get_referrers(bodies[0])))
        bodies.append(closure.body)
        return call(self, closure, v, arguments, body)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(memo.CallMemo, "call", collecting)
        reads = parse("(def f: .left.a; f), (def g: .right.b; g)").analyse(FIELDS)
    assert alive_at_second_call == [True]
    assert paths(reads) == {"left.a", "right.b"}


def test_a_call_under_another_refinement_is_evaluated_anew() -> None:
    text = 'def f: .left.a | .x; f, (if (.left.a | type) == "string" then f else 0 end)'
    with _counting() as seen:
        parse(text).analyse(FIELDS)
    assert seen == ["run", "run"]
    _assert_memo_changes_nothing(text, FIELDS)


# ``$v`` is computed, so a test of it refines its binding and no read.
_COMPUTED = "(.left.a | tojson | fromjson) as $v"
_TESTED = '(if ($v | type) == "string" then {} else 0 end)'


def test_a_call_that_cannot_read_a_refined_variable_is_replayed_under_its_refinement() -> None:
    text = f"def f: .left.b | .x; {_COMPUTED} | f, {_TESTED.format('f')}"
    with _counting() as seen:
        parse(text).analyse(FIELDS)
    assert seen == ["run", "replay"]
    _assert_memo_changes_nothing(text, FIELDS)


@pytest.mark.parametrize(
    "text",
    [
        f"{_COMPUTED} | def f: $v | .x; f, {_TESTED.format('f')}",
        f"def f(g): g | .x; {_COMPUTED} | f($v), {_TESTED.format('f($v)')}",
        f"def f(g): def h: g | .x; h; {_COMPUTED} | f($v), {_TESTED.format('f($v)')}",
    ],
    ids=["captured", "filter-argument", "argument-of-an-inner-def"],
)
def test_a_call_that_can_read_a_refined_variable_is_evaluated_anew_under_its_refinement(text: str) -> None:
    with _counting() as seen:
        parse(text).analyse(FIELDS)
    assert seen[:2] == ["run", "run"]
    _assert_memo_changes_nothing(text, FIELDS)


def test_the_narrowing_a_replay_leaves_is_the_one_a_new_evaluation_leaves(monkeypatch: pytest.MonkeyPatch) -> None:
    # Of the narrowing's state, the refinement in force (``_allowed``, ``_emptied``) and the parts no run reaches
    # (``_no_run``) are given back when a refinement is left, and a call is evaluated anew under another; the
    # iterations numbered (``_bindings``) are what a call leaves behind.
    text = (
        "def f: .left.x[] | .y; "
        'f, (if (.left.x | type) == "array" then f, f else 0 end), (.left.x[] | if . then f, f else f end), f'
    )
    states: list[list[dict[str, object]]] = [[], []]
    for kept, switch in zip(states, (_counting, _memo_off), strict=True):
        narrowings: list[Narrowing] = []
        init = Narrowing.__init__

        def made(narrowing: Narrowing, narrowings: list[Narrowing] = narrowings, init: Callable = init) -> None:
            init(narrowing)
            narrowings.append(narrowing)

        def state(value: Value, kept: list[dict[str, object]] = kept, narrowings: list[Narrowing] = narrowings) -> None:
            kept.append(dict(vars(narrowings[0])))

        with switch(), _after_each_call(state), pytest.MonkeyPatch.context() as patch:
            patch.setattr(Narrowing, "__init__", made)
            parse(text).analyse(FIELDS)
    assert set(states[0][0]) == {"_allowed", "_emptied", "_no_run", "_bindings"}
    assert states[0] == states[1]
    assert len(states[0]) == 7


def test_a_doubling_chain_of_calls_fits_a_small_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    text = _doubling_chain(".a.x, .a.y", 14) + "; [f14] | length"
    with _memo_off():
        fresh = parse(text).analyse()
    monkeypatch.setattr(evaluator, "_STEP_BUDGET", 2000)
    reads = parse(text).analyse()
    assert reads == fresh
    assert paths(reads) == {".a.x", ".a.y"}
