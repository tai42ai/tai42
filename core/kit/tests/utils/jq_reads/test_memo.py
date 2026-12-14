"""The call memo: a call evaluated again with what an earlier call was evaluated with replays that evaluation, and the
analysis is the one a new evaluation of every call gives."""

import gc
import random
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import pytest

from tai42_kit.utils.data.jq_reads import DocumentTyping, IndexFailure, Typing, evaluator, memo, parse
from tai42_kit.utils.data.jq_reads.facts import Analysis
from tai42_kit.utils.data.jq_reads.functions import Argument, Closure
from tai42_kit.utils.data.jq_reads.memo import Numbering
from tai42_kit.utils.data.jq_reads.narrowing import Narrowing
from tai42_kit.utils.data.jq_reads.paths import ElementStep
from tai42_kit.utils.data.jq_reads.recorder import ReadRecorder
from tai42_kit.utils.data.jq_reads.values import Alt, Value

from ._generated_programs import random_prelude, random_program
from ._panel import Panel, Recorder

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


@contextmanager
def _memos() -> Iterator[list[memo.CallMemo]]:
    """Every call memo an analysis makes."""
    made: list[memo.CallMemo] = []
    init = memo.CallMemo.__init__

    def kept(self: memo.CallMemo, *args: object) -> None:
        init(self, *args)  # type: ignore[arg-type]
        made.append(self)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(memo.CallMemo, "__init__", kept)
        yield made


def _traces(calls: memo.CallMemo) -> list[memo.Trace]:
    return [entry.trace for entry in calls._entries.values()]


def _made_after(item: object, at: Numbering) -> bool:
    """Whether ``item`` carries a binding or copy number above ``at``."""
    if isinstance(item, ElementStep):
        return item.binding > at.bindings
    if isinstance(item, Alt):
        return item.copy > at.copies or _made_after(item.origin, at)
    if isinstance(item, frozenset | tuple):
        return any(_made_after(part, at) for part in item)
    if isinstance(item, dict):
        return any(_made_after(part, at) for part in item.values())
    return False


def _is_read(effect: memo.Effect) -> bool:
    door, _ = effect
    return isinstance(getattr(door, "__self__", None), memo.TracedReads)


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


def _facts(text: str, typing: Typing, prelude: str | None = None) -> tuple[Analysis, Recorder]:
    listener = Recorder()
    return parse(text, prelude).analyse(typing, listener), listener


def _assert_memo_changes_nothing(text: str, typing: Typing, prelude: str | None = None) -> None:
    analysis, listener = _facts(text, typing, prelude)
    with _memo_off():
        fresh, fresh_listener = _facts(text, typing, prelude)
    assert analysis == fresh, (prelude, text)
    # A listener is told no read again on a replay, and neither the order nor the number of its tellings is a fact of
    # the program: only the set of reads it is told is.
    assert set(listener.keys) == set(fresh_listener.keys), (prelude, text)
    assert set(listener.reaches) == set(fresh_listener.reaches), (prelude, text)


@pytest.mark.parametrize("text", _DEFS)
@pytest.mark.parametrize("typing", [Panel(), DocumentTyping()], ids=["panel", "document"])
def test_a_program_of_defs_has_the_facts_a_new_evaluation_of_every_call_gives(text: str, typing: Typing) -> None:
    _assert_memo_changes_nothing(text, typing)


def test_generated_programs_have_the_facts_a_new_evaluation_of_every_call_gives() -> None:
    rng = random.Random(20261008)
    for _ in range(300):
        _assert_memo_changes_nothing(random_program(rng, 4, ()), Panel())


def test_generated_programs_calling_generated_defs_again_have_the_facts_a_new_evaluation_gives() -> None:
    rng = random.Random(20261009)
    with _counting() as seen:
        for _ in range(300):
            prelude, calls = random_prelude(rng)
            first, second = rng.choice(calls), rng.choice(calls)
            text = f"({random_program(rng, 2, ())}) | {first}, ({second} | {first}), {second}, [{first}]"
            _assert_memo_changes_nothing(text, Panel(), prelude)
    # The corpus replays calls: a call repeated on the same input with the same arguments.
    assert seen.count("replay") >= 300


def test_each_replay_numbers_its_iteration_anew() -> None:
    # ``$b`` is an element of another evaluation of the iteration than ``$a``: the test on ``$a`` refines nothing of
    # ``$b``, whose key step then fails on no category.
    text = 'def e: .left.x[]; e as $a | e as $b | if ($a | type) == "number" then $b.k else 0 end'
    with _counting() as seen:
        analysis, _ = _facts(text, Panel())
    assert seen == ["run", "replay"]
    assert analysis.index_failures == ()
    assert analysis.reads.fields["left"].keys == frozenset({"x"})


def test_each_replay_numbers_its_copy_anew() -> None:
    # ``$b`` is another copy than ``$a``: the test on a read off ``$a`` refines nothing read off ``$b``.
    text = 'def c: .left | .k = 1; c as $a | c as $b | if ($a.z | type) == "number" then $b.z.w else 0 end'
    with _counting() as seen:
        analysis, _ = _facts(text, Panel())
    assert seen == ["run", "replay"]
    assert analysis.index_failures == ()


def test_a_replay_adds_the_failures_of_its_reached_parts_and_none_of_the_others() -> None:
    # Each call numbers an iteration; ``.z`` fails only in a part no run reaches, ``.x`` in one a run reaches.
    text = (
        "def f: .left.x[] as $e | "
        '(if (.left.a | type) == "string" and false then .left.a.z else $e end), '
        '(if (.left.a | type) == "string" then .left.a.x else $e end); f, f'
    )
    with _counting() as seen:
        analysis, _ = _facts(text, Panel())
    assert seen == ["run", "replay"]
    assert analysis.index_failures == (IndexFailure(("left", "a"), "x", "string"),)
    _assert_memo_changes_nothing(text, Panel())


def test_a_replay_gives_the_value_a_new_evaluation_gives() -> None:
    # Each call numbers an iteration and a copy of its own.
    text = "def f: .left.a[], (.left | .k = 1); [f, f, f] | .[2]"
    values: list[list[Value]] = [[], []]
    for kept, switch in zip(values, (_counting, _memo_off), strict=True):
        with switch(), _after_each_call(kept.append):
            _facts(text, Panel())
    assert values[0] == values[1]
    assert len({frozenset(value) for value in values[0]}) == 3


def test_a_replay_is_charged_against_the_step_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = ", ".join(["f"] * 1000)
    text = f"def f: .left.a; [{calls}]"
    assert _facts(text, Panel())[0].reads.fallback_reason is None
    monkeypatch.setattr(evaluator, "_STEP_BUDGET", 1000)
    with _counting() as seen:
        analysis, _ = _facts(text, Panel())
    assert seen[0] == "run"
    assert set(seen[1:]) == {"replay"}
    assert analysis.reads.fallback_reason == "too many evaluation steps to analyse"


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
            alive_at_second_call.append(
                any(isinstance(held, Closure) and held.body is bodies[0] for held in gc.get_objects())
            )
        bodies.append(closure.body)
        return call(self, closure, v, arguments, body)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(memo.CallMemo, "call", collecting)
        analysis, _ = _facts("(def f: .left.a; f), (def g: .right.b; g)", Panel())
    assert alive_at_second_call == [True]
    assert analysis.reads.fields["left"].keys == frozenset({"a"})
    assert analysis.reads.fields["right"].keys == frozenset({"b"})


def test_a_call_under_another_refinement_is_evaluated_anew() -> None:
    text = 'def f: .left.a | .x; f, (if (.left.a | type) == "string" then f else 0 end)'
    with _counting() as seen:
        analysis, _ = _facts(text, Panel())
    assert seen == ["run", "run"]
    assert analysis.index_failures == (IndexFailure(("left", "a"), "x", "string"),)


# ``$v`` is computed, so a test of it refines its binding and no read.
_COMPUTED = "(.left.a | tojson | fromjson) as $v"
_TESTED = '(if ($v | type) == "string" then {} else 0 end)'


def test_a_call_that_cannot_read_a_refined_variable_is_replayed_under_its_refinement() -> None:
    text = f"def f: .left.b | .x; {_COMPUTED} | f, {_TESTED.format('f')}"
    with _counting() as seen:
        _facts(text, Panel())
    assert seen == ["run", "replay"]
    _assert_memo_changes_nothing(text, Panel())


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
        analysis, _ = _facts(text, Panel())
    assert seen[:2] == ["run", "run"]
    assert IndexFailure(None, "x", "string") in analysis.index_failures
    _assert_memo_changes_nothing(text, Panel())


def test_a_call_no_run_reaches_replays_none_of_its_failures() -> None:
    text = 'def f: .left.a | .x; (if (.left.a | type) == "string" and false then f else 0 end), f'
    _assert_memo_changes_nothing(text, Panel())
    assert _facts(text, Panel())[0].index_failures == ()


def test_a_trace_carries_every_read_the_recorder_is_told() -> None:
    # Every door a read reaches the recorder through is one the trace records and a replay tells again.
    def doors(kind: type) -> set[str]:
        return {name for name in vars(kind) if not name.startswith("_")}

    assert doors(memo.TracedReads) == doors(ReadRecorder)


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
            _facts(text, Panel())
    assert set(states[0][0]) == {"_allowed", "_emptied", "_no_run", "_bindings"}
    assert states[0] == states[1]
    assert len(states[0]) == 7


def test_a_doubling_chain_with_no_iteration_holds_no_effect_and_fits_a_small_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every read of the chain is of one path, told in the first evaluation of ``f0``: no replay tells anything again.
    text = _doubling_chain(".a.x, .a.y", 14) + "; [f14] | length"
    with _memo_off():
        fresh, fresh_listener = _facts(text, DocumentTyping())
    monkeypatch.setattr(evaluator, "_STEP_BUDGET", 2000)
    with _memos() as memos:
        analysis, listener = _facts(text, DocumentTyping())
    assert analysis.reads.fallback_reason is None
    assert analysis == fresh
    assert set(listener.keys) == set(fresh_listener.keys)
    assert sum(len(trace.effects) for trace in _traces(memos[0])) == 0


def test_a_read_a_replay_makes_again_is_not_told_again() -> None:
    _, listener = _facts("def f: .a.x; f, f", DocumentTyping())
    assert len(listener.keys) == len(set(listener.keys))


def test_a_trace_holds_only_the_reads_numbered_by_its_call_and_a_replay_is_charged_for_them() -> None:
    text = _doubling_chain(".a[] | .x", 2) + "; f2"
    charged: list[tuple[int, int]] = []
    replay = memo.CallMemo._replay

    def counted(self: memo.CallMemo, trace: memo.Trace) -> Value:
        reads = [effect for effect in trace.effects if _is_read(effect)]
        charged.append((trace.size, 1 + len(trace.value) + len(reads)))
        return replay(self, trace)

    with _memos() as memos, pytest.MonkeyPatch.context() as patch:
        patch.setattr(memo.CallMemo, "_replay", counted)
        _, listener = _facts(text, DocumentTyping())
    traces = _traces(memos[0])
    assert len(traces) == 3
    for trace in traces:
        reads = [told for door, told in trace.effects if _is_read((door, told))]
        assert reads
        assert all(_made_after(told, trace.at) for told in reads)
    assert len(charged) == 2
    assert all(size == expected for size, expected in charged)
    with _memo_off():
        _, fresh_listener = _facts(text, DocumentTyping())
    assert set(listener.keys) == set(fresh_listener.keys)
    assert set(listener.reaches) == set(fresh_listener.reaches)


def test_a_finding_of_a_call_is_told_again_where_each_replay_of_an_enclosing_call_is() -> None:
    # ``g``'s trace holds the failure of the ``f`` it calls; the ``g`` in the part no run reaches is evaluated anew
    # and its failure dropped where that part ends.
    text = (
        "def f: .left.a | .x; def g: f, f; "
        'g, (if (.left.a | type) == "string" then g, (if false then g else 0 end) else 0 end), g'
    )
    analysis, _ = _facts(text, Panel())
    assert analysis.index_failures == (IndexFailure(("left", "a"), "x", "string"),)
    _assert_memo_changes_nothing(text, Panel())


def test_a_replayed_call_of_a_modelled_function_tells_its_variable_reads_again() -> None:
    text = "def f: lookup(.left.a) | .x; f, f"
    with _counting() as seen:
        analysis, _ = _facts(text, Panel())
    assert seen == ["run", "replay"]
    assert "table" in analysis.reads.variables
    _assert_memo_changes_nothing(text, Panel())


def test_the_effects_held_grow_with_the_nesting_depth_not_with_the_calls() -> None:
    depth = 6
    text = _doubling_chain(".a[] | .x", depth) + f"; f{depth}"
    with _memos() as memos:
        _facts(text, DocumentTyping())
    traces = _traces(memos[0])
    assert all(len(set(trace.effects)) == len(trace.effects) for trace in traces)
    distinct = {(door, told) for trace in traces for door, told in trace.effects}
    assert sum(len(trace.effects) for trace in traces) <= (depth + 1) * len(distinct)
