r"""What a jq program reads and where it fails: a type analysis of the program under its consumer's typing.

A conservative abstract evaluation of the program's syntax tree under one
:class:`~tai42_kit.utils.data.jq_reads.typing.Typing`. A value is a set of alternatives (:class:`Alt`), each a jq
value category (``null``, ``boolean``, ``number``, ``string``, ``array``, ``object``, or ``any`` when nothing is
known) and the read path from the program's input that reached it (``None`` when the value is computed). The program
starts on its input object; a path step takes its categories from the typing
(:mod:`~tai42_kit.utils.data.jq_reads.path_steps`). The empty set is a value no run produces.

What the evaluation learns (:class:`~tai42_kit.utils.data.jq_reads.facts.Analysis`; the read set is recorded by
:class:`~tai42_kit.utils.data.jq_reads.recorder.ReadRecorder`, which tells the consumer's listener every read):

- the read set (:class:`~tai42_kit.utils.data.jq_reads.facts.ReadSet`): the literal keys read off the ``.`` (when
  the typing declares it a source), off each declared field and off each variable the program evaluates, and whether
  each may be read whole;
- every step jq raises on (:class:`IndexFailure`): a key step on an ``array``, a ``string``, a ``number`` or a
  ``boolean``, a number index on an ``object`` or a scalar (a comma of number literals, ``[0, 1]``, included: each of
  its indexes raises where one would, and the elements it yields are several values, so they are not typed), a slice of
  an ``object``, a ``number`` or a ``boolean``, an iteration of ``null`` or a scalar. A failing alternative is a failure
  when every alternative of the same read (the same read path) that is not ``null`` fails the step — a ``//`` fallback
  or another ``if`` arm is another value, not an alternative of the read — and it is dropped from the result, so nothing
  downstream of a failure is typed from it. A ``null`` or an unknown alternative never fails a key step;
- every ``==`` / ``!=`` against a scalar literal whose result is constant (:class:`ConstantComparison`, by the rule
  of :mod:`~tai42_kit.utils.data.jq_reads.comparisons`). An operand with a second alternative (a ``//``
  fallback, another ``if`` arm, a ``catch``) is no constant comparison.

A key step, a bracket string key, a pipe, an ``as`` alias, a ``//`` alternative, a ``try`` body, an ``if`` branch, a
fold's accumulator, an assignment's path and a string's ``\(...)`` interpolations all carry the alternatives, so a read
is typed however the program spells it. A scalar literal's alternative holds its value, and a variable bound to it
or a parameter given it carries it. An ``if`` condition narrows the branches it guards: ``type == "<category>"`` (or
``!=``) of a value, a comparison of a value with ``null``, and a value used as the condition itself (truthiness)
restrict the alternatives that value may have, under the variable, the input ``.`` or the read path it is, in the
branch it selects and in every later branch, and a condition decided on every run (a comparison of known values, a
value jq takes as true or as false on every run) rules out the branch it never takes, a later ``elif`` condition
included; a left side of ``//`` that always yields an output jq takes as true rules out its right side
(:mod:`~tai42_kit.utils.data.jq_reads.narrowing`, :mod:`~tai42_kit.utils.data.jq_reads.outputs`). The right operand of
``and`` / ``or`` and of ``//`` are narrowed the same way by the left one, and the stages of a pipe (a condition's
included) after an ``if`` stage with a branch that never yields, ``select(f)`` among them, by the branches that may.
Each evaluation of an iteration binds its elements anew, so a test on the element a pipe or an ``as`` is on narrows
that element and no other iteration of the same path. A part no run reaches finds no failure or comparison. The facts
report read paths without bindings.

Soundness of the read set. Data reaches a program only as ``.`` at program start and as the variables it does not
bind itself; each such variable is a source of its own (read path ``$name``). The functions a program calls are its
own defs (the prelude defs it reaches are parsed with it, :mod:`~tai42_kit.utils.data.jq_reads.program`) or builtins.
Every production of the subset either applies a recognised path step to a source or *consumes* it (marks the sources
it may hold as read whole), and a value derived from a consumed value carries no data the analysis has not already
accounted for. A path expression into a variable the program does not bind (an assignment's path, the argument of
``path``, ``del`` or ``pick``), beyond what the expression's input is read from, reads that variable whole, its steps
reads as any read's (the key step at its end included): jq may reject it with an error that prints the variable's
value.
A plain ``=`` reads nothing of the entries it replaces: the key step that ends each path of its target
(:func:`~tai42_kit.utils.data.jq_reads.syntax_node.path_ends`) writes its key, reading the holder it steps off, whose
category decides the failure as for any key step, and the target's old value is not consumed; an update (``|=``,
``+=``, …, ``//=``) reads its path. A path that ends inside an expression the analysis does not follow (a call, a def's
parameter, an element step, ``..``) is read as any other. So a program's access to an entry of a source happens only
through a recorded literal key step or inside a value already marked whole: deleting every unrecorded entry of a source
not marked whole leaves the program's results unchanged and raises the same errors; the text of a jq error that prints a
value shows the value as the program was handed it, so a program that catches such a text and uses it sees the cut.
Every branch is evaluated and its reads count, but what follows a stage that narrowing proves yields on no run (a test
no value it may hold passes, a comparison of known values every jq build decides alike) is given no value and so reads
nothing, as no run reads through it. A def's body is read only where it is called, on the call's input, as jq runs it.

The functions a program defines and its calls of them are read as
:mod:`~tai42_kit.utils.data.jq_reads.functions` says, and a function's call of itself inside its own body as
:mod:`~tai42_kit.utils.data.jq_reads.recursion` says: the body is evaluated until what its calls of itself yield and
what they are given settle, and what such a call is given beyond what the call that entered the body was given is
consumed.

A builtin call is read as :mod:`~tai42_kit.utils.data.jq_reads.builtin_calls` says. A dynamic index (``.a[$k]``)
asserts nothing.

A program that leaves the analysed subset raises :class:`UnboundedProgramError`, as does one whose analysis takes more
than ``_STEP_BUDGET`` steps. A step is the evaluation of a syntax node, an alternative of the value it is given or of
the value it yields, a binding of a scope it builds (a def, an ``as``, a fold's variable, a call's parameters over its
def's scope), a read refined by a condition a junction or a pipe is built from, a pair of an alternative of a path
expression's target and one of its input, or a pair of alternatives of two compared values; the rest of the analysis's
work follows its steps, so the budget bounds its time for every program. A def's body is evaluated once per distinct
call and replayed after (:mod:`~tai42_kit.utils.data.jq_reads.memo`), so a chain of defs that each call the one
before twice the same way costs a replay per call; a call whose input or arguments differ is evaluated again, a body
that calls itself is evaluated once more each time what its calls of itself yield or are given grows, and a
stage of a pipe that may take one of two reads (an ``if`` whose branches step to different keys, a comma of two keys)
doubles the alternatives of the value the next stage is given.
"""

from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from typing import Final

from tai42_kit.utils.data.jq_reads.builtin_calls import BuiltinCalls, argument_input
from tai42_kit.utils.data.jq_reads.comparisons import constant_comparison
from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError
from tai42_kit.utils.data.jq_reads.facts import Analysis, ConstantComparison, IndexFailure
from tai42_kit.utils.data.jq_reads.functions import Argument, Body, Closure, Scope, call, define
from tai42_kit.utils.data.jq_reads.listener import ReadListener
from tai42_kit.utils.data.jq_reads.memo import CallMemo, Numbering, TracedReads
from tai42_kit.utils.data.jq_reads.narrowing import (
    EQUALITY_OPERATORS,
    EVERYWHERE,
    INPUT,
    JUNCTION_OPERATORS,
    NO_RUN,
    Condition,
    Narrowing,
    Operand,
    Refinement,
    Tested,
    TestedName,
    computes_type,
    is_not,
)
from tai42_kit.utils.data.jq_reads.outputs import never_yields, yields
from tai42_kit.utils.data.jq_reads.path_steps import PathSteps
from tai42_kit.utils.data.jq_reads.paths import ElementStep
from tai42_kit.utils.data.jq_reads.recorder import ReadRecorder
from tai42_kit.utils.data.jq_reads.recursion import UNKNOWN_FILTER, Recursions
from tai42_kit.utils.data.jq_reads.syntax import JqLiteral, literal_value
from tai42_kit.utils.data.jq_reads.syntax_node import BINDING_STAGES, SyntaxNode, path_ends
from tai42_kit.utils.data.jq_reads.typing import Typing
from tai42_kit.utils.data.jq_reads.values import ANY, Alt, Value, alternatives, computed

__all__ = ["TOO_DEEP", "evaluate"]

TOO_DEEP: Final = "nesting too deep to analyse"
"""The fallback reason of a program nested deeper than the analysis recurses."""
_STEP_BUDGET: Final = 2_000_000
"""Stops an analysis that would not end in time."""
_TOO_MANY_STEPS: Final = "too many evaluation steps to analyse"


def evaluate(node: SyntaxNode, typing: Typing, listener: ReadListener) -> Analysis:
    """The facts of the parsed program ``node`` under ``typing``, every read told to ``listener``.

    Raises :class:`UnboundedProgramError` when the program leaves the analysed subset, nests deeper than
    :data:`TOO_DEEP` allows or takes more than ``_STEP_BUDGET`` steps (module docstring).
    """
    analysis = _Analysis(typing, listener)
    try:
        # The program's results leave it whole: whatever source data they carry is read.
        analysis.reads.consume(analysis.eval(node, frozenset({Alt("object", ())}), Scope({}, {})))
    except RecursionError:
        raise UnboundedProgramError(TOO_DEEP) from None
    return Analysis(
        reads=analysis.reads.read_set(),
        index_failures=tuple(analysis.index_failures),
        constant_comparisons=tuple(analysis.constant_comparisons),
    )


# --- abstract evaluation ----------------------------------------------------------------------------------------


class _Analysis:
    def __init__(self, typing: Typing, listener: ReadListener) -> None:
        self._typing = typing
        self.index_failures: dict[IndexFailure, None] = {}
        self.constant_comparisons: dict[ConstantComparison, None] = {}
        self._narrowing = Narrowing()
        self._copies = 0
        self._steps = 0
        self._calls = CallMemo(self._narrowing, self._numbering, self._advance, self._charge)
        self.reads = TracedReads(ReadRecorder(typing, listener), self._calls)
        self._recursions = Recursions(
            self._calls, self._numbering, self._advance, self.reads.consume, self._findings, self._drop_findings
        )
        self._path_steps = PathSteps(typing, self.reads, self._add_failure)
        self._builtins = BuiltinCalls(self.eval, self.reads, typing, self._charge)
        self._literals: dict[int, tuple[SyntaxNode, Value]] = {}
        """The value of each literal node evaluated, by the node's identity; the entry holds the node."""
        self._written: dict[int, SyntaxNode] = {}
        """The key steps that end the paths of each plain assignment's target evaluated, by the node's identity: each
        writes its key and records no read of it."""

    # --- the numbering and the findings a call's trace replays --------------------------------------------------

    def _numbering(self) -> Numbering:
        return Numbering(self._narrowing.bound, self._copies)

    def _advance(self, made: Numbering) -> None:
        self._narrowing.advance(made.bindings)
        self._copies += made.copies

    def _add_failure(self, failure: IndexFailure) -> None:
        """Record ``failure``, and where a run reaches hold it for the calls open (:meth:`CallMemo.finding`).

        One found where no run reaches is dropped where that part ends (:meth:`_reached`), so it is no effect of the
        call.
        """
        if self._narrowing.reaches:
            self._calls.finding(self._add_failure, failure)
        self.index_failures[failure] = None

    def _findings(self) -> tuple[int, ...]:
        """How many findings are recorded and held for the call open: a mark :meth:`_drop_findings` returns to."""
        return len(self.index_failures), len(self.constant_comparisons), self._calls.held_findings()

    def _drop_findings(self, mark: tuple[int, ...]) -> None:
        """Drop the findings recorded since ``mark`` (:meth:`_findings`)."""
        failures, comparisons, held = mark
        _truncate(self.index_failures, failures)
        _truncate(self.constant_comparisons, comparisons)
        self._calls.drop_findings(held)

    def _add_comparison(self, comparison: ConstantComparison) -> None:
        """Record ``comparison``, held for the calls open as :meth:`_add_failure` holds a failure."""
        if self._narrowing.reaches:
            self._calls.finding(self._add_comparison, comparison)
        self.constant_comparisons[comparison] = None

    # --- evaluation ---------------------------------------------------------------------------------------------

    def eval(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        """The abstract value ``node`` produces from the input ``v`` under the bindings ``env``."""
        self._charge(1 + len(v))
        produced = _EVALUATORS[node.kind](self, node, v, env)
        self._charge(len(produced))
        return self._refined(produced)

    def _charge(self, steps: int) -> None:
        """Count ``steps`` against ``_STEP_BUDGET``; past it the program is not analysed."""
        self._steps += steps
        if self._steps > _STEP_BUDGET:
            raise UnboundedProgramError(_TOO_MANY_STEPS)

    def _refined(self, value: Value) -> Value:
        return self._narrowing.refine(value) if self._narrowing.active else value

    def _condition(self, node: SyntaxNode, v: Value, env: Scope, bound: int) -> Condition:
        """The value ``node`` produces as a condition, evaluated once, and what it refines where it holds and fails.

        ``bound`` is the narrowing's bindings taken where the test started.
        """
        if node.kind == "pipe":
            return self._pipe_condition(node.children, v, env, bound)
        if node.kind == "compare":
            compared = self._compare(node, v, env, bound)
            return compared._replace(value=self._refined(compared.value))
        if node.kind == "consume_op" and node.name in JUNCTION_OPERATORS:
            joined = self._junction(node, v, env, bound)
            return joined._replace(value=self._refined(joined.value))
        if node.kind == "call":
            membership = self._builtins.membership(node, v, env)
            if membership is not None:
                self._charge(1 + len(v) + len(membership.value))
                return membership
        value = self.eval(node, v, env)
        if is_not(node):
            holds, fails = Narrowing.truthiness(Tested(v, INPUT), bound)
            return Condition(value, fails, holds)
        return Condition(value, *Narrowing.truthiness(Tested(value, _name(node, env)), bound))

    def _pipe_condition(self, stages: Sequence[SyntaxNode], v: Value, env: Scope, bound: int) -> Condition:
        """The pipe of ``stages`` as a condition: it narrows by its last stage, read on the earlier stages' result.

        An element the earlier stages bind is one value inside the condition only, so what each stage's rest refines
        is scoped to where that stage starts; a pipe ending in ``not`` decides as the reverse of the stage before it.
        From a binding stage on, the rest of the pipe is a condition by its value. A stage that guards the stages after
        it (:meth:`_guard`) narrows them as in any pipe, and the condition holds or fails only where a run gets past it.
        """
        starts: list[int] = []
        index = 0
        past: Refinement | None = None  # where a run gets past every guard among the stages, when one is
        with ExitStack() as past_guards:
            while True:
                stage, after = stages[index], len(stages) - index - 1
                if stage.kind in BINDING_STAGES:
                    value = self._refined(self._eval_stages(stages[index:], v, env))
                    condition = Condition(value, *Narrowing.truthiness(Tested(value), bound))
                    break
                if not after:
                    condition = self._condition(stage, v, env, bound)
                    break
                if after == 1 and is_not(stages[-1]):
                    head = self._condition(stage, v, env, bound)
                    condition = Condition(self.eval(stages[-1], head.value, env), head.fails, head.holds)
                    break
                starts.append(bound)
                if _guards(stage):
                    v, guarded = self._guard(stage, v, env, past_guards)
                    past = guarded if past is None else Narrowing.compose(past, guarded)
                else:
                    v = self.eval(stage, v, env)
                bound = self._narrowing.bound
                index += 1
        if past is not None:
            condition = Condition(
                condition.value, Narrowing.compose(past, condition.holds), Narrowing.compose(past, condition.fails)
            )
        for start in reversed(starts):
            self._charge_refinements(condition)
            condition = Narrowing.scoped(condition._replace(value=self._refined(condition.value)), start)
        return condition

    def _eval_identity(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        return v

    def _eval_pipe(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        return self._eval_stages(node.children, v, env)

    def _eval_stages(self, stages: Sequence[SyntaxNode], v: Value, env: Scope) -> Value:
        """The value of the pipe of ``stages`` from the input ``v``: each stage runs on the value of the one before.

        A binding stage passes its input on and binds for the stages after it: ``E as $x`` the value of ``E`` on its
        input, a run of defs each of its defs. An ``if`` stage with a branch that never yields narrows the stages after
        it by where it yields (:meth:`Narrowing.past`); where no run gets past it they yield nothing.
        """
        last = len(stages) - 1
        with ExitStack() as past_guards:
            for index, stage in enumerate(stages):
                if stage.kind == "as":
                    env = env.binding(self._charge, {stage.name: self.eval(stage.children[0], v, env)})
                elif stage.kind == "defs":
                    env = define(stage.children, env, self._charge)
                elif index < last and _guards(stage):
                    v = self._guard(stage, v, env, past_guards)[0]
                else:
                    v = self.eval(stage, v, env)
            return v

    def _guard(self, stage: SyntaxNode, v: Value, env: Scope, past_guards: ExitStack) -> tuple[Value, Refinement]:
        """The value of the ``if`` pipe ``stage`` that guards the stages after it, and where a run gets past it.

        The stages after it are evaluated there: where it holds is entered into ``past_guards``, which the pipe keeps
        open over them. Where no run gets past it, they yield nothing.
        """
        bound = self._narrowing.bound
        self._charge(1 + len(v))
        produced, yielding = self._if(stage, v, env, yielding=True)
        self._charge(len(produced))
        value = self._refined(produced)
        past = Narrowing.past(yielding, bound)
        if not past_guards.enter_context(self._reached(past)):
            value = frozenset()
        return value, past

    def _eval_comma(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        out: set[Alt] = set()
        for operand in node.children:
            out |= self.eval(operand, v, env)
        return frozenset(out)

    def _eval_alt(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        """``a // b // …``: each operand's outputs that are neither ``false`` nor ``null``, and the last one's outputs.

        ``a // b // c`` is ``a // (b // c)``: an operand runs only where every operand before it yields no other
        output, so it is evaluated where each of them is falsy.
        """
        *firsts, last = node.children
        out: set[Alt] = set()
        with ExitStack() as fallen_through:
            reached = True
            for operand in firsts:
                bound = self._narrowing.bound
                value = self.eval(operand, v, env)
                if reached:
                    out.update(alt for alt in value if alt.category != "null")
                falsy = Narrowing.falsy(operand, Tested(value, _name(operand, env)), bound=bound)
                reached = fallen_through.enter_context(self._reached(falsy))
                v = Narrowing.restricted_input(v, falsy)
            value = self.eval(last, v, env)
            if reached:
                out |= value
        return frozenset(out)

    def _eval_consumed(self, node: SyntaxNode, v: Value, env: Scope) -> None:
        for child in node.children:
            self.reads.consume(self.eval(child, v, env))

    def _eval_arithmetic(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        """An arithmetic chain: its operands are consumed."""
        self._eval_consumed(node, v, env)
        return computed("any")

    def _eval_operator(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        """A unary ``-`` or a logical operator: the operand of ``-`` is consumed."""
        if node.name in JUNCTION_OPERATORS:
            return self._eval_junction(node, v, env)
        self._eval_consumed(node, v, env)
        return computed("any")

    def _eval_junction(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        return self._junction(node, v, env, self._narrowing.bound).value

    def _junction(self, node: SyntaxNode, v: Value, env: Scope, bound: int) -> Condition:
        """``a and b and …`` / ``a or b or …``, read as ``(a and b) and …``.

        Each operand after the first runs only where the junction of those before it holds (``and``) or fails
        (``or``).
        """
        first, *others = node.children
        joined = self._condition(first, v, env, bound)
        self.reads.consume(joined.value)
        for operand in others:
            side = Narrowing.right_side(node, joined)
            with self._reached(side) as reached:
                right = self._condition(operand, Narrowing.restricted_input(v, side), env, bound)
                self.reads.consume(right.value)
            self._charge_refinements(joined)
            if reached:
                self._charge_refinements(right)
            joined = Condition(computed("boolean"), *Narrowing.junction(node, joined, right if reached else None))
        return joined

    def _charge_refinements(self, condition: Condition) -> None:
        """Charge the reads ``condition`` refines, which a refinement built from it copies."""
        self._charge(len(condition.holds.allowed) + len(condition.fails.allowed))

    def _eval_collect(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        self._eval_consumed(node, v, env)
        return computed("array")

    def _eval_compare(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        return self._compare(node, v, env, self._narrowing.bound).value

    def _compare(self, node: SyntaxNode, v: Value, env: Scope, bound: int) -> Condition:
        left_node, right_node = node.children
        left = self._operand(left_node, v, env)
        right = self._operand(right_node, v, env)
        self.reads.consume(left.tested.value)
        self.reads.consume(right.tested.value)
        if node.name in EQUALITY_OPERATORS:
            self._charge(len(left.tested.value) * len(right.tested.value))
            self._record_comparison(left.tested.value, right_node, node.name)
            self._record_comparison(right.tested.value, left_node, node.name)
        return Condition(computed("boolean"), *Narrowing.comparison(node.name, (left, right), bound))

    def _operand(self, node: SyntaxNode, v: Value, env: Scope, name: TestedName = INPUT) -> Operand:
        """A comparison operand's value, and the value whose ``type`` it computes (``type``, or ``X | type``).

        ``v`` is the operand's input, and ``name`` the name it has (:class:`Tested`).
        """
        if node.kind == "pipe" and computes_type(node):
            *heads, last = node.children
            for head in heads:
                name = _name(head, env, name)
                v = self.eval(head, v, env)
            tail = self._operand(last, v, env, name)
            return Operand(Tested(self._refined(tail.tested.value)), tail.type_subject)
        value = self.eval(node, v, env)
        return Operand(Tested(value, _name(node, env, name)), Tested(v, name) if computes_type(node) else None)

    def _record_comparison(self, operand: Value, other: SyntaxNode, op: str) -> None:
        """Record ``operand op <other>`` when its result is the same on every run."""
        comparison = constant_comparison(operand, other, op, self._typing.declaration)
        if comparison is not None:
            self._add_comparison(comparison)

    def _eval_assign(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        """``path op value``: the result is ``v`` with the path rewritten.

        The path's steps are reads of ``v``; a plain ``=`` reads nothing of the entries it replaces: the key step that
        ends each path of its target writes and the old value is not consumed, while an update (``|=``, ``+=``, …,
        ``//=``) reads its path.
        """
        path_node, value_node = node.children
        plain = node.name == "="
        if plain:
            self._written.update((id(step), step) for step in path_ends(path_node))
        target = self.eval(path_node, v, env)
        self._charge(len(target) * len(v))
        self.reads.record_path_target(target, v)
        value = self.eval(value_node, target if node.name == "|=" else v, env)
        replaced = frozenset() if plain else target
        # The result is ``v`` rewritten: a copy that carries ``v``'s whole sources (the target is one of their
        # subtrees), in categories no longer known; a read off it is a read of the copy, not of the data it was made
        # from. Every other source is read whole here: one the copy cannot carry (a followed source or a value read
        # below one), and every whole source of the assigned value, which lands under each of the target's paths,
        # where reads off the copy do not follow it.
        self._copies += 1
        whole = self.reads.is_whole_source
        self.reads.consume(frozenset(alt for alt in v | replaced if not whole(alt)) | value)
        carried = frozenset(Alt("any", alt.origin, self._copies) for alt in v if whole(alt))
        return carried | computed("any")

    def _eval_path(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        """A chain of path steps (``.a[0].b``), walked along its targets in a loop.

        Each step is a syntax node evaluated on the input ``v``, as its own evaluation would: what it does before its
        target is evaluated runs outermost step first, then the steps are taken on the target's value innermost first,
        each one's value refined where it is.
        """
        chain = [node]
        while chain[-1].children[0].kind in _PATH_STEPS:
            chain.append(chain[-1].children[0])
        takes: list[Callable[[Value], Value]] = []
        for step in chain:
            if step is not node:
                self._charge(1 + len(v))
            takes.append(_PATH_STEPS[step.kind](self, step, v, env))
        value = self.eval(chain[-1].children[0], v, env)
        for step, take in zip(reversed(chain), reversed(takes), strict=True):
            value = take(value)
            if step is not node:
                self._charge(len(value))
                value = self._refined(value)
        return value

    def _take_key(self, node: SyntaxNode, v: Value, env: Scope) -> Callable[[Value], Value]:
        step = self._path_steps.written_key if id(node) in self._written else self._path_steps.key
        return lambda target: step(target, node.name)

    def _take_number_index(self, node: SyntaxNode, v: Value, env: Scope) -> Callable[[Value], Value]:
        step = ElementStep(node.name)
        return lambda target: self._path_steps.element(target, step, iterate=False)

    def _take_number_indexes(self, node: SyntaxNode, v: Value, env: Scope) -> Callable[[Value], Value]:
        step = ElementStep(node.name)
        return lambda target: self._path_steps.elements(target, step)

    def _take_iterate(self, node: SyntaxNode, v: Value, env: Scope) -> Callable[[Value], Value]:
        step = self._narrowing.iteration_step()
        return lambda target: self._path_steps.element(target, step, iterate=True)

    def _take_dynamic_index(self, node: SyntaxNode, v: Value, env: Scope) -> Callable[[Value], Value]:
        def take(target: Value) -> Value:
            self.reads.consume(self.eval(node.children[1], v, env))
            self.reads.consume(frozenset(alt for alt in target if self.reads.is_whole_source(alt)))
            for alt in target:
                self.reads.record_reach(alt.origin, ElementStep())
            return computed("any")

        return take

    def _take_slice(self, node: SyntaxNode, v: Value, env: Scope) -> Callable[[Value], Value]:
        """A slice's bounds are evaluated before its target."""
        bounds = node.children[1:]
        for bound in bounds:
            self.reads.consume(self.eval(bound, v, env))
        texts = [bound.name if bound.kind == "number" else "" for bound in bounds]
        lower, upper = ("", *texts) if node.name == "upper" else (*texts, "") if node.name == "lower" else texts
        step = ElementStep(f"{lower}:{upper}")
        return lambda target: self._path_steps.slice(target, step)

    def _eval_recurse(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        self.reads.consume(v)
        return computed("any")

    def _eval_number(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        return self._literal(node)

    def _eval_literal(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        # A ``literal`` node with no name is the empty array ``[]``.
        return self._literal(node)

    def _eval_string(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        self._eval_consumed(node, v, env)
        return self._literal(node)

    def _literal(self, node: SyntaxNode) -> Value:
        """The value of the literal ``node``, read off its text once per analysis."""
        entry = self._literals.get(id(node))
        if entry is None:
            entry = self._literals[id(node)] = (node, _known(literal_value(node)))
        return entry[1]

    def _eval_var(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        binding = env.variable(node.name)
        if binding is not None:
            return self._narrowing.variable(binding)
        root = f"${node.name}"
        self.reads.record_variable(root)
        declared = self._typing.variables.get(node.name)
        return alternatives(declared.categories if declared is not None else ANY, (root,))

    def _eval_object(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        for entry in node.children:
            self._eval_consumed(entry, v, env)
        return computed("object")

    def _eval_try(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        out = self.eval(node.children[0], v, env)
        if len(node.children) > 1:
            # The handler's input is the error value: a message, or whatever ``error`` was given.
            out |= self.eval(node.children[1], computed("any"), env)
        return out

    def _eval_call(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        return self._builtins.value(node, v, env)

    def _eval_recursive_call(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        """A def's call of itself: the summary of its def's calls, what it is given covered by their context.

        A filter it does not pass on is applied to any input, as a builtin's argument is (:mod:`.recursion`).
        """
        closure = env.bound_function(f"{node.name}/{len(node.children)}")
        summary = self._recursions.summary(closure)
        reached = self._narrowing.reaches
        self._charge(summary.cover_input(v, reached))
        for index, (param, argument) in enumerate(zip(closure.params, node.children, strict=True)):
            if param.kind == "var":
                self._charge(summary.cover_argument(index, self.eval(argument, v, env), reached))
            if not summary.passes_on(index, argument, env):
                self.reads.consume(self.eval(argument, argument_input(v), env))
                forgotten = summary.forget_filter(index, reached)
                if forgotten is not None:
                    self.reads.consume(self.eval(forgotten.node, argument_input(summary.input), forgotten.env))
        return self._recursions.use(summary)

    def _eval_unknown_filter(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        """A filter of unknown output: it may read its input, so it is consumed."""
        self.reads.consume(v)
        return computed("any")

    def _eval_local_call(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        return call(self.eval, self._charge, self._apply, node, v, env)

    def _apply(self, closure: Closure, v: Value, arguments: tuple[Argument, ...], body: Body) -> Value:
        """A call's body evaluated through the memo, to its fixpoint where it calls itself."""
        return self._calls.call(closure, v, arguments, lambda: self._recursions.settle(closure, v, arguments, body))

    def _eval_if(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        return self._if(node, v, env, yielding=False)[0]

    def _if(self, node: SyntaxNode, v: Value, env: Scope, *, yielding: bool) -> tuple[Value, Refinement]:
        """The value of the ``if`` ``node``, and where it yields.

        Where it yields is, when ``yielding``, where a branch that may yield is taken (:data:`NO_RUN` where none is),
        and :data:`EVERYWHERE` when not ``yielding``.
        """
        out: set[Alt] = set()
        children = node.children
        where, failed = (NO_RUN, EVERYWHERE) if yielding else (EVERYWHERE, EVERYWHERE)
        with ExitStack() as ruled_out:  # each condition's failure holds for every later part
            for i in range(0, len(children), 2):
                with self._reached(EVERYWHERE):
                    condition = self._condition(children[i], v, env, self._narrowing.bound)
                    self.reads.consume(condition.value)
                out |= self._eval_branch(children[i + 1], v, env, condition.holds)
                if yielding:
                    if not never_yields(children[i + 1]):
                        where = Narrowing.either(where, Narrowing.compose(failed, condition.holds))
                    failed = Narrowing.compose(failed, condition.fails)
                ruled_out.enter_context(self._narrowing.within(condition.fails))
                v = Narrowing.restricted_input(v, condition.fails)
            if node.extra:
                out |= self._eval_branch(node.extra[0][0], v, env, EVERYWHERE)
            elif self._narrowing.reaches:
                out |= self._narrowing.refine(v)
        if yielding and not (node.extra and never_yields(node.extra[0][0])):
            where = Narrowing.either(where, failed)
        return frozenset(out), where

    def _eval_branch(self, branch: SyntaxNode, v: Value, env: Scope, refinement: Refinement) -> Value:
        """The value of an ``if`` branch where ``refinement`` holds, on its input ``v``."""
        with self._reached(refinement) as reached:
            value = self.eval(branch, Narrowing.restricted_input(v, refinement), env)
        return value if reached else frozenset()

    @contextmanager
    def _reached(self, refinement: Refinement) -> Iterator[bool]:
        """Evaluate, inside the block, where ``refinement`` holds; give whether any run reaches that part.

        A part no run reaches finds no failure or comparison, and its value is never used; its reads still count, so
        the run state keeps what it reads.
        """
        with self._narrowing.within(refinement):
            if self._narrowing.reaches:
                yield True
                return
            failures, comparisons = len(self.index_failures), len(self.constant_comparisons)
            try:
                yield False
            finally:
                _truncate(self.index_failures, failures)
                _truncate(self.constant_comparisons, comparisons)

    def _eval_fold(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        source, init, update, *extract = node.children
        bound = self.eval(source, v, env)
        inner_env = env.binding(self._charge, {node.name: bound})
        start = self.eval(init, v, env)
        # The state an update reads is the initial value or a state an earlier update made, of categories not known.
        updated = self.eval(update, start | computed("any"), inner_env)
        self.reads.consume(updated)
        if node.kind == "reduce":
            # An empty source leaves the initial value as the result; any other leaves the last update's state, null
            # where that update gives no output. Whether it may is not always known, so that null is an unknown value,
            # on which no step is said to fail.
            left = start | updated
            return left if yields(update) else left | computed("any")
        if extract:
            # The extract runs on the state each update made.
            return self.eval(extract[0], updated, inner_env)
        return computed("any")


def _guards(node: SyntaxNode) -> bool:
    """Whether ``node`` is an ``if`` with a branch, its ``else`` included, that never yields."""
    return node.kind == "if" and (
        any(never_yields(branch) for branch in node.children[1::2])
        or bool(node.extra and never_yields(node.extra[0][0]))
    )


def _truncate[K](found: dict[K, None], size: int) -> None:
    """Drop the entries recorded in ``found`` after its first ``size``, newest first."""
    while len(found) > size:
        found.popitem()


def _known(literal: JqLiteral | None) -> Value:
    """The value of a literal: its category, and the scalar it is when that is known; no literal is the ``[]``."""
    if literal is None:
        return computed("array")
    known = literal.value if literal.known and literal.category in ("boolean", "number", "string") else None
    return frozenset({Alt(literal.category, None, constant=known)})


def _name(node: SyntaxNode, env: Scope, input_name: TestedName = INPUT) -> TestedName:
    """The name the value of ``node`` has where it is: its variable's binding, or ``input_name`` for the input ``.``."""
    if node.kind == "identity":
        return input_name
    if node.kind == "var":
        return env.variable(node.name)
    return None


_EVALUATORS: Final[dict[str, Callable[[_Analysis, SyntaxNode, Value, Scope], Value]]] = {
    "identity": _Analysis._eval_identity,
    "pipe": _Analysis._eval_pipe,
    "comma": _Analysis._eval_comma,
    "alt": _Analysis._eval_alt,
    "assign": _Analysis._eval_assign,
    "compare": _Analysis._eval_compare,
    "consume_op": _Analysis._eval_operator,
    "arithmetic": _Analysis._eval_arithmetic,
    "collect": _Analysis._eval_collect,
    "key": _Analysis._eval_path,
    "number_index": _Analysis._eval_path,
    "number_indexes": _Analysis._eval_path,
    "iterate": _Analysis._eval_path,
    "dynamic_index": _Analysis._eval_path,
    "slice": _Analysis._eval_path,
    "recurse": _Analysis._eval_recurse,
    "number": _Analysis._eval_number,
    "literal": _Analysis._eval_literal,
    "string": _Analysis._eval_string,
    "var": _Analysis._eval_var,
    "object": _Analysis._eval_object,
    "if": _Analysis._eval_if,
    "try": _Analysis._eval_try,
    "reduce": _Analysis._eval_fold,
    "foreach": _Analysis._eval_fold,
    "call": _Analysis._eval_call,
    "local_call": _Analysis._eval_local_call,
    "recursive_call": _Analysis._eval_recursive_call,
    UNKNOWN_FILTER.kind: _Analysis._eval_unknown_filter,
}

_PATH_STEPS: Final[dict[str, Callable[[_Analysis, SyntaxNode, Value, Scope], Callable[[Value], Value]]]] = {
    "key": _Analysis._take_key,
    "number_index": _Analysis._take_number_index,
    "number_indexes": _Analysis._take_number_indexes,
    "iterate": _Analysis._take_iterate,
    "dynamic_index": _Analysis._take_dynamic_index,
    "slice": _Analysis._take_slice,
}
"""What each path step does before its target is evaluated, and the step it then takes on the target's value."""
