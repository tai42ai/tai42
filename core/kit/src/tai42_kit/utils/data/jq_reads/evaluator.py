r"""What a jq program reads and where it fails: a type analysis of the program under its consumer's typing.

A conservative abstract evaluation of the program's syntax tree under one
:class:`~tai42_kit.utils.data.jq_reads.typing.Typing`. A value is a set of alternatives (:class:`Alt`), each a jq
value category (``null``, ``boolean``, ``number``, ``string``, ``array``, ``object``, or ``any`` when nothing is
known) and the read path from the program's input that reached it (``None`` when the value is computed). The program
starts on its input object; a key step on a declared field, on a known entry of a field or a variable, or deeper takes
its categories from the typing. The empty set is a value no run produces.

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
is typed however the program spells it. An ``if`` condition narrows the branches it guards: ``type == "<category>"`` (or
``!=``) of a value, a comparison of a value with ``null``, and a value used as the condition itself (truthiness)
restrict the alternatives that value's read path may have in the branch it selects and in every later branch, and a
scalar literal condition rules out the branch it never takes, a later ``elif`` condition included; a condition whose
every output jq takes as true rules out its ``else``, and a left side of ``//`` that always yields such an output rules
out its right side (:mod:`~tai42_kit.utils.data.jq_reads.narrowing`,
:mod:`~tai42_kit.utils.data.jq_reads.outputs`). Each evaluation of an iteration binds its elements anew,
so a test on the element a pipe or an ``as`` is on narrows that element and no other iteration of the same path. A part
no run reaches finds no failure or comparison. The facts report read paths without bindings.

Soundness of the read set. Data reaches a program only as ``.`` at program start and as the variables it does not
bind itself; each such variable is a source of its own (read path ``$name``). The functions a program calls are its
own defs (the prelude defs it reaches are parsed with it, :mod:`~tai42_kit.utils.data.jq_reads.program`) or builtins.
Every production of the subset either applies a recognised path step to a source or *consumes* it (marks the sources
it may hold as read whole), and a value derived from a consumed value carries no data the analysis has not already
accounted for. A path expression into a variable (an assignment's path, the argument of ``path``, ``del`` or ``pick``)
reads that variable whole: jq rejects it with an error that prints the variable's value. So a program's access to an
entry of a source happens only through a recorded literal key step or inside a value already marked whole: deleting
every unrecorded entry of a source not marked whole leaves the program's results (and its errors) unchanged. Narrowing
changes no read: every branch is evaluated. A def's body is read only where it is called, on the call's input, as jq
runs it.

The functions a program defines and its calls of them are read as
:mod:`~tai42_kit.utils.data.jq_reads.functions` says. A function's call of itself inside its own body is
not followed: its result may be anything the body returns on another input, so the call consumes its input and the
outputs of its arguments as a builtin call does (below), and every variable the body and the functions it calls take
from their defs' scopes.

No builtin is modelled beyond the output category of ``type`` (a string), ``not`` (a boolean) and ``length`` (a number)
(:data:`~tai42_kit.utils.data.jq_reads.values.BUILTIN_OUTPUTS`): a builtin call consumes its input and
the outputs of its arguments, so ``length``, ``keys``, ``to_entries``, ``getpath``, ``paths``, ``del``, ``map`` or
``select`` over the ``.`` or a whole source read it whole. ``empty`` and ``error(msg)`` consume no input: ``empty``
yields nothing and ``error(msg)`` raises its message, the output of its argument, which it consumes; a bare
``error`` raises its input, so it consumes it. The message of ``error(msg)`` runs on the ``.`` itself, as jq runs
it. Every other call's arguments see the ``.`` as a value of unknown category (its reads are still
recorded) and every other input as unknown: what a builtin passes its filter argument is not followed, so
nothing is asserted inside it from the input's type. A dynamic index (``.a[$k]``) asserts nothing. A call the typing
models (:class:`~tai42_kit.utils.data.jq_reads.typing.FunctionModel`) consumes the same, then reads the variable
entries its model names and yields the value its model gives.

A program that leaves the analysed subset raises :class:`UnboundedProgramError`, as does one whose analysis takes more
than ``_STEP_BUDGET`` steps. A step is the evaluation of a syntax node, an alternative of the value it is given or of
the value it yields, a binding of a scope it builds (a def, an ``as``, a fold's variable, a call's parameters over its
def's scope), a read refined by a condition a junction or a pipe is built from, or a pair of an alternative of a path
expression's target and one of its input; the rest of the analysis's work follows its steps, so the budget bounds its
time for every program. A def's body is evaluated once per distinct call and replayed after
(:mod:`~tai42_kit.utils.data.jq_reads.memo`), so a chain of defs that each call the one before twice the same way
costs a replay per call; a call whose input or arguments differ is evaluated again, and a stage of a pipe that may take
one of two reads (an ``if`` whose branches step to different keys, a comma of two keys) doubles the alternatives of the
value the next stage is given.
"""

from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from typing import Final

from tai42_kit.utils.data.jq_reads.comparisons import constant_comparison
from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError
from tai42_kit.utils.data.jq_reads.facts import Analysis, ConstantComparison, IndexFailure
from tai42_kit.utils.data.jq_reads.functions import Scope, call, captured, define
from tai42_kit.utils.data.jq_reads.listener import ReadListener
from tai42_kit.utils.data.jq_reads.memo import CallMemo, Numbering, TracedReads
from tai42_kit.utils.data.jq_reads.narrowing import (
    EQUALITY_OPERATORS,
    EVERYWHERE,
    JUNCTION_OPERATORS,
    Condition,
    Narrowing,
    Operand,
    Refinement,
    computes_type,
    is_not,
)
from tai42_kit.utils.data.jq_reads.paths import ElementStep, PathSegment, read_path
from tai42_kit.utils.data.jq_reads.recorder import ReadRecorder
from tai42_kit.utils.data.jq_reads.syntax import literal_value
from tai42_kit.utils.data.jq_reads.syntax_node import BINDING_STAGES, SyntaxNode
from tai42_kit.utils.data.jq_reads.typing import Typing
from tai42_kit.utils.data.jq_reads.values import ANY, BUILTIN_OUTPUTS, Alt, Origin, Value

__all__ = ["TOO_DEEP", "evaluate"]

TOO_DEEP: Final = "nesting too deep to analyse"
"""The fallback reason of a program nested deeper than the analysis recurses."""
_STEP_BUDGET: Final = 2_000_000
"""Stops an analysis that would not end in time."""
_TOO_MANY_STEPS: Final = "too many evaluation steps to analyse"
_KEY_FAILS: Final = frozenset({"array", "string", "number", "boolean"})
# The builtins whose argument is a path expression into their input.
_PATH_BUILTINS: Final = frozenset({"path", "del", "pick"})
_INPUT_FREE_BUILTINS: Final = frozenset({"empty/0", "error/1"})
"""The builtins, by ``name/arity``, whose input reaches neither their output nor their error."""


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


def _of(categories: frozenset[str], origin: Origin | None, copy: int = 0) -> Value:
    return frozenset([Alt(category, origin, copy) for category in categories])


def _computed(category: str) -> Value:
    return frozenset({Alt(category, None)})


def _extend(origin: Origin | None, step: PathSegment) -> Origin | None:
    return None if origin is None else (*origin, step)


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

    def _add_comparison(self, comparison: ConstantComparison) -> None:
        """Record ``comparison``, held for the calls open as :meth:`_add_failure` holds a failure."""
        if self._narrowing.reaches:
            self._calls.finding(self._add_comparison, comparison)
        self.constant_comparisons[comparison] = None

    # --- path steps ---------------------------------------------------------------------------------------------

    def _step(self, value: Value, step: PathSegment, typed: Callable[[Alt], Value | None]) -> Value:
        """Apply ``step`` to each alternative of ``value``: ``typed`` gives its result, or ``None`` when jq raises.

        A failing alternative is dropped from the result. It is recorded as a failure when no alternative of the same
        read (the same origin) that is not ``null`` survives the step: the read then raises here whenever it holds a
        value, while a read whose other categories pass (an error that is a string or an object) proves nothing. A
        read's ``null`` failure is recorded after its other ones, so the first failure of a read names the type it
        holds when it holds a value.
        """
        if len(value) == 1:
            (alt,) = value
            result = typed(alt)
            if result is None:
                self._add_failure(_index_failure(alt, step))
                return frozenset()
            return result
        out: set[Alt] = set()
        failing: list[Alt] = []
        survivors: set[Origin | None] = set()
        for alt in value:
            result = typed(alt)
            if result is None:
                failing.append(alt)
                continue
            out |= result
            if alt.category != "null":
                survivors.add(alt.origin)
        failures = [_index_failure(alt, step) for alt in failing if alt.origin not in survivors]
        for failure in sorted(failures, key=lambda failure: (failure.category == "null", repr(failure))):
            self._add_failure(failure)
        return frozenset(out)

    def key_step(self, value: Value, key: str) -> Value:
        return self._step(value, key, lambda alt: self._key_alt(alt, key))

    def _key_alt(self, alt: Alt, key: str) -> Value | None:
        if alt.origin is not None:
            self.reads.record_key(alt.origin, key)
        if alt.category in _KEY_FAILS:
            return None
        child = _extend(alt.origin, key)
        if alt.category != "object":
            return frozenset({alt._replace(origin=child)})
        if alt.copy:
            # A copy's fields are whatever the assignment left there, which the typing does not type.
            return _of(ANY, child, alt.copy)
        return self._object_field(alt.origin, key)

    def _object_field(self, origin: Origin | None, key: str) -> Value:
        """The field ``key`` of the object read at ``origin``, typed by the typing."""
        typing = self._typing
        if origin is None:
            return _computed("any")
        child = (*origin, key)
        if origin == ():
            declared = typing.fields.get(key)
            if declared is not None:
                return _of(declared.categories, child)
            if typing.closed:
                return _computed("null")
        elif len(origin) == 1 and isinstance(origin[0], str):
            head = origin[0]
            declared = typing.variables.get(head[1:]) if head.startswith("$") else typing.fields.get(head)
            if declared is not None and declared.entries is not None:
                return _of(declared.entries.get(key, declared.unknown), child)
        return _of(typing.field(child), child)

    def _element_alt(self, alt: Alt, step: ElementStep, *, iterate: bool) -> Value | None:
        if self.reads.is_whole_source(alt):
            # The ``.`` and a source not followed are read whole by an index or an iteration.
            self.reads.consume(frozenset({alt}))
            if alt.category == "object" and not iterate:
                return None
            return _computed("any")
        self.reads.record_element(alt.origin)
        child = _extend(alt.origin, step)
        if alt.category == "array":
            if alt.origin is not None and not alt.copy:
                return _of(self._typing.element(alt.origin), child)
            return _of(ANY, child, alt.copy)
        if alt.category == "object":
            # An object's values are any value, reached by the same read as its other categories' elements.
            return _of(ANY, child, alt.copy) if iterate else None
        if alt.category == "null":
            # ``null[n]`` is null; iterating null raises.
            return None if iterate else _of(frozenset({"null"}), child, alt.copy)
        if alt.category == "any":
            return _of(ANY, child, alt.copy)
        return None

    def _slice_alt(self, alt: Alt) -> Value | None:
        if self.reads.is_whole_source(alt):
            self.reads.consume(frozenset({alt}))
        else:
            self.reads.record_element(alt.origin)
        if alt.category in ("array", "string", "null", "any"):
            return _computed(alt.category)
        return None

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
        value = self.eval(node, v, env)
        if is_not(node):
            holds, fails = Narrowing.truthiness(v, bound)
            return Condition(value, fails, holds)
        literal = Narrowing.literal(node)
        return Condition(value, *(literal if literal is not None else Narrowing.truthiness(value, bound)))

    def _pipe_condition(self, stages: Sequence[SyntaxNode], v: Value, env: Scope, bound: int) -> Condition:
        """The pipe of ``stages`` as a condition: it narrows by its last stage, read on the earlier stages' result.

        An element the earlier stages bind is one value inside the condition only, so what each stage's rest refines
        is scoped to where that stage starts; a pipe ending in ``not`` decides as the reverse of the stage before it.
        From a binding stage on, the rest of the pipe is a condition by its value.
        """
        starts: list[int] = []
        index = 0
        while True:
            stage, after = stages[index], len(stages) - index - 1
            if stage.kind in BINDING_STAGES:
                value = self._refined(self._eval_stages(stages[index:], v, env))
                condition = Condition(value, *Narrowing.truthiness(value, bound))
                break
            if not after:
                condition = self._condition(stage, v, env, bound)
                break
            if after == 1 and is_not(stages[-1]):
                head = self._condition(stage, v, env, bound)
                condition = Condition(self.eval(stages[-1], head.value, env), head.fails, head.holds)
                break
            starts.append(bound)
            v = self.eval(stage, v, env)
            bound = self._narrowing.bound
            index += 1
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
        input, a run of defs each of its defs.
        """
        for stage in stages:
            if stage.kind == "as":
                env = env.binding(self._charge, {stage.name: self.eval(stage.children[0], v, env)})
            elif stage.kind == "defs":
                env = define(stage.children, env, self._charge)
            else:
                v = self.eval(stage, v, env)
        return v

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
                falsy = self._narrowing.falsy(operand, value, bound=bound)
                reached = fallen_through.enter_context(self._reached(falsy))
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
        return _computed("any")

    def _eval_operator(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        """A unary ``-`` or a logical operator: the operand of ``-`` is consumed."""
        if node.name in JUNCTION_OPERATORS:
            return self._eval_junction(node, v, env)
        self._eval_consumed(node, v, env)
        return _computed("any")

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
            with self._reached(Narrowing.right_side(node, joined)) as reached:
                right = self._condition(operand, v, env, bound)
                self.reads.consume(right.value)
            self._charge_refinements(joined)
            if reached:
                self._charge_refinements(right)
            joined = Condition(_computed("boolean"), *Narrowing.junction(node, joined, right if reached else None))
        return joined

    def _charge_refinements(self, condition: Condition) -> None:
        """Charge the reads ``condition`` refines, which a refinement built from it copies."""
        self._charge(len(condition.holds.allowed) + len(condition.fails.allowed))

    def _eval_collect(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        self._eval_consumed(node, v, env)
        return _computed("array")

    def _eval_compare(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        return self._compare(node, v, env, self._narrowing.bound).value

    def _compare(self, node: SyntaxNode, v: Value, env: Scope, bound: int) -> Condition:
        left_node, right_node = node.children
        left = self._operand(left_node, v, env)
        right = self._operand(right_node, v, env)
        self.reads.consume(left.value)
        self.reads.consume(right.value)
        if node.name in EQUALITY_OPERATORS:
            self._record_comparison(left.value, right_node, node.name)
            self._record_comparison(right.value, left_node, node.name)
        return Condition(_computed("boolean"), *Narrowing.comparison(node.name, (left, right), bound))

    def _operand(self, node: SyntaxNode, v: Value, env: Scope) -> Operand:
        """A comparison operand's value, and the value whose ``type`` it computes (``type``, or ``X | type``)."""
        if node.kind == "pipe" and computes_type(node):
            *heads, last = node.children
            for head in heads:
                v = self.eval(head, v, env)
            tail = self._operand(last, v, env)
            return Operand(node, self._refined(tail.value), tail.type_subject)
        value = self.eval(node, v, env)
        return Operand(node, value, v if computes_type(node) else None)

    def _record_comparison(self, operand: Value, other: SyntaxNode, op: str) -> None:
        """Record ``operand op <other>`` when its result is the same on every run."""
        comparison = constant_comparison(operand, other, op, self._typing.declaration)
        if comparison is not None:
            self._add_comparison(comparison)

    def _eval_assign(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        """``path op value``: the path's steps are reads of ``v``; the result is ``v`` with the path rewritten."""
        path_node, value_node = node.children
        target = self.eval(path_node, v, env)
        self._charge(len(target) * len(v))
        self.reads.record_path_target(target, v)
        value = self.eval(value_node, target if node.name == "|=" else v, env)
        # The result is ``v`` rewritten: a copy that carries ``v``'s whole sources (the target is one of their
        # subtrees), in categories no longer known; a read off it is a read of the copy, not of the data it was made
        # from. Every other source is read whole here: one the copy cannot carry (a followed source or a value read
        # below one), and every whole source of the assigned value, which lands under each of the target's paths,
        # where reads off the copy do not follow it.
        self._copies += 1
        whole = self.reads.is_whole_source
        self.reads.consume(frozenset(alt for alt in v | target if not whole(alt)) | value)
        carried = frozenset(Alt("any", alt.origin, self._copies) for alt in v if whole(alt))
        return carried | _computed("any")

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
        return lambda target: self.key_step(target, node.name)

    def _take_number_index(self, node: SyntaxNode, v: Value, env: Scope) -> Callable[[Value], Value]:
        step = ElementStep(node.name)
        return lambda target: self._step(target, step, lambda a: self._element_alt(a, step, iterate=False))

    def _take_number_indexes(self, node: SyntaxNode, v: Value, env: Scope) -> Callable[[Value], Value]:
        """Several number indexes (``.a[0, 1]``): each raises where one would; their elements are several values."""
        step = ElementStep(node.name)

        def typed(alt: Alt) -> Value | None:
            element = self._element_alt(alt, step, iterate=False)
            if element is None:
                return None
            self.reads.consume(element)
            return _computed("any")

        return lambda target: self._step(target, step, typed)

    def _take_iterate(self, node: SyntaxNode, v: Value, env: Scope) -> Callable[[Value], Value]:
        step = self._narrowing.iteration_step()
        return lambda target: self._step(target, step, lambda a: self._element_alt(a, step, iterate=True))

    def _take_dynamic_index(self, node: SyntaxNode, v: Value, env: Scope) -> Callable[[Value], Value]:
        def take(target: Value) -> Value:
            self.reads.consume(self.eval(node.children[1], v, env))
            self.reads.consume(frozenset(alt for alt in target if self.reads.is_whole_source(alt)))
            for alt in target:
                self.reads.record_reach(alt.origin, ElementStep())
            return _computed("any")

        return take

    def _take_slice(self, node: SyntaxNode, v: Value, env: Scope) -> Callable[[Value], Value]:
        """A slice's bounds are evaluated before its target."""
        bounds = node.children[1:]
        for bound in bounds:
            self.reads.consume(self.eval(bound, v, env))
        texts = [bound.name if bound.kind == "number" else "" for bound in bounds]
        lower, upper = ("", *texts) if node.name == "upper" else (*texts, "") if node.name == "lower" else texts
        step = ElementStep(f"{lower}:{upper}")
        return lambda target: self._step(target, step, self._slice_alt)

    def _eval_recurse(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        self.reads.consume(v)
        return _computed("any")

    def _eval_number(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        return _computed("number")

    def _eval_literal(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        literal = literal_value(node)
        # A ``literal`` node with no name is the empty array ``[]``.
        return _computed(literal.category if literal is not None else "array")

    def _eval_string(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        self._eval_consumed(node, v, env)
        return _computed("string")

    def _eval_var(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        bound = env.variable(node.name)
        if bound is not None:
            return bound
        root = f"${node.name}"
        self.reads.record_variable(root)
        declared = self._typing.variables.get(node.name)
        return _of(declared.categories if declared is not None else ANY, (root,))

    def _eval_object(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        for entry in node.children:
            self._eval_consumed(entry, v, env)
        return _computed("object")

    def _eval_try(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        out = self.eval(node.children[0], v, env)
        if len(node.children) > 1:
            # The handler's input is the error value: a message, or whatever ``error`` was given.
            out |= self.eval(node.children[1], _computed("any"), env)
        return out

    def _eval_call(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        """A builtin call, or a call the typing models."""
        if f"{node.name}/{len(node.children)}" in _INPUT_FREE_BUILTINS:
            self._consume_arguments(node, v, env)  # the message reads the call's input as any program does
        else:
            self._consume_call(node, v, env)
        model = self._typing.function(node.name, len(node.children))
        if model is not None:
            arguments = tuple(_literal_step(argument) for argument in node.children)
            self.reads.record_variable_reads(model.variable_reads(arguments))
            return model.result(arguments)
        if node.children:
            return _computed("any")
        return _computed(BUILTIN_OUTPUTS.get(node.name, "any"))

    def _eval_recursive_call(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        """A def's call of itself: its output is unknown, so all it may return is consumed (module docstring)."""
        self._consume_call(node, v, env)
        for part, scope in captured(env.bound_function(f"{node.name}/{len(node.children)}")):
            self._charge(1)
            if part.kind == "var":
                self.reads.consume(self._eval_var(part, v, scope))
        return _computed("any")

    def _consume_call(self, node: SyntaxNode, v: Value, env: Scope) -> None:
        """Consume a builtin call's input and the outputs of its arguments (see the module docstring)."""
        self.reads.consume(v)
        argument_input = frozenset(Alt("any", (), alt.copy) if alt.origin == () else Alt("any", None) for alt in v)
        self._consume_arguments(node, argument_input, env)

    def _consume_arguments(self, node: SyntaxNode, argument_input: Value, env: Scope) -> None:
        """Consume the outputs of a call's arguments, each evaluated on ``argument_input``."""
        for argument in node.children:
            value = self.eval(argument, argument_input, env)
            if node.name in _PATH_BUILTINS:
                self._charge(len(value) * len(argument_input))
                self.reads.record_path_target(value, argument_input)
            self.reads.consume(value)

    def _eval_local_call(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        return call(self.eval, self._charge, self._calls.call, node, v, env)

    def _eval_if(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        out: set[Alt] = set()
        children = node.children
        with ExitStack() as ruled_out:  # each condition's failure holds for every later part
            for i in range(0, len(children), 2):
                with self._reached(EVERYWHERE):
                    condition = self._condition(children[i], v, env, self._narrowing.bound)
                    self.reads.consume(condition.value)
                out |= self._eval_branch(children[i + 1], v, env, condition.holds)
                ruled_out.enter_context(self._narrowing.within(condition.fails))
            if node.extra:
                out |= self._eval_branch(node.extra[0][0], v, env, EVERYWHERE)
            elif self._narrowing.reaches:
                out |= self._narrowing.refine(v)
        return frozenset(out)

    def _eval_branch(self, branch: SyntaxNode, v: Value, env: Scope, refinement: Refinement) -> Value:
        """The value of an ``if`` branch where ``refinement`` holds."""
        with self._reached(refinement) as reached:
            value = self.eval(branch, v, env)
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
        updated = self.eval(update, start | _computed("any"), inner_env)
        self.reads.consume(updated)
        if node.kind == "reduce":
            # An empty source leaves the initial value as the result; any other leaves the last update's state.
            return start | updated
        if extract:
            # The extract runs on the state each update made.
            return self.eval(extract[0], updated, inner_env)
        return _computed("any")


def _truncate[K](found: dict[K, None], size: int) -> None:
    """Drop the entries recorded in ``found`` after its first ``size``, newest first."""
    while len(found) > size:
        found.popitem()


def _literal_step(node: SyntaxNode) -> PathSegment:
    """The key a string literal argument names, or an element step (any key) for any other argument."""
    literal = literal_value(node)
    if literal is not None and literal.category == "string" and literal.known and isinstance(literal.value, str):
        return literal.value
    return ElementStep()


def _index_failure(alt: Alt, step: PathSegment) -> IndexFailure:
    """The failure of ``step`` on ``alt``, its read path and its step reported without bindings."""
    origin = read_path(alt.origin) if alt.origin is not None else None
    (reported_step,) = read_path((step,))
    return IndexFailure(origin, reported_step, alt.category)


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
