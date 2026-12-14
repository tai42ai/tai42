"""How :mod:`.jq_reads` reads a def that calls itself: its body evaluated to a least fixpoint over a context.

A def's call of itself (a ``recursive_call``: a def's own name inside its body, or inside a def nested in it,
:mod:`~tai42_kit.utils.data.jq_reads.functions`) runs the body again, on another input and other arguments, to a depth
no analysis knows. The call that enters a def whose body calls itself evaluates that body over a *context*: the input
and the arguments of that call, widened by those of the calls of itself. Each call of itself yields the *summary*,
what the evaluations of the body have yielded so far (nothing at first), and the body is evaluated again until neither
the summary nor the context grows; the last evaluation's value is the call's value, and the findings of the evaluations
before it are dropped. Its reads are those of every evaluation.

A call of itself is covered by the context when each alternative of its input and of each ``$x`` argument is one the
context holds or a narrower one (the same read off the same data, of a category or a scalar the context's alternative
allows), and each parameter the body applies as a filter is given the filter the context binds, passed on by name. An
alternative not covered is consumed, so whatever the body reads off it at any depth is inside a read already whole,
and the context takes it as a computed value of its category and scalar. A filter not passed on is applied to a value
of unknown category and its outputs consumed, as a builtin's argument is; the context then binds its parameter to
:data:`UNKNOWN_FILTER`, a filter that consumes its input and yields any value, and the filter it bound before is
consumed the same way. A call of itself where no run reaches widens no context: its value is never used, and what it is
given is consumed.

The summary holds an evaluation's outputs with the iteration bindings and assignment copies made since the fixpoint
started numbered as one; each use of it numbers them anew, so two uses are two evaluations of an iteration and two
copies. From the second evaluation on, an output reached by a read the summary does not hold is consumed and held as a
computed value of its category and scalar: a read that grows with the depth of the recursion is read whole where it
starts to grow. The context and the summary so range over finite sets (the reads of the first evaluation and the
computed values of the program's categories and scalars), and the evaluation ends; the step budget bounds it as it
bounds every evaluation.

The call memo keeps no call that reads a summary while it is being settled (:meth:`CallMemo.depends`).
"""

from collections.abc import Callable
from typing import Final

from tai42_kit.utils.data.jq_reads.functions import Argument, Body, Closure, Scope
from tai42_kit.utils.data.jq_reads.memo import CallMemo, Numbering
from tai42_kit.utils.data.jq_reads.paths import ElementStep, PathSegment
from tai42_kit.utils.data.jq_reads.syntax_node import SyntaxNode, walk
from tai42_kit.utils.data.jq_reads.values import Alt, Value

__all__ = ["UNKNOWN_FILTER", "Recursions", "Summary"]

UNKNOWN_FILTER: Final = SyntaxNode("unknown_filter")
"""The body of a filter parameter a call of itself gives another filter: it consumes its input and yields any value."""

_MADE: Final = -1
"""The binding or copy number the summary holds for one the fixpoint made."""


class Summary:
    """The fixpoint of one call of a def whose body calls itself: its context, and what its calls of itself yield."""

    def __init__(
        self,
        closure: Closure,
        v: Value,
        arguments: tuple[Argument, ...],
        filters: tuple[bool, ...],
        at: Numbering,
        consume: Callable[[Value], None],
    ) -> None:
        """The context of the call of ``closure`` on ``v`` with ``arguments``; numbers above ``at`` it made.

        ``filters`` tells, per parameter, whether the body applies it as a filter; ``consume`` reads a value whole.
        """
        self.closure = closure
        self.input = v
        self.arguments = list(arguments)
        self.output: Value = frozenset()
        self.used = False
        """Whether a call of itself read the summary in the evaluation running."""
        self.grown = False
        """Whether the context grew in the evaluation running."""
        self.numbered = False
        """Whether the summary holds a binding or copy the fixpoint made."""
        self._filters = filters
        self._at = at
        self._consume = consume
        self._taken = False

    def cover_input(self, value: Value, reached: bool) -> int:
        """Cover the input ``value`` of a call of itself, where a run reaches it when ``reached``; give its cost."""
        self.input, cost = self._covered(value, self.input, reached)
        return cost

    def cover_argument(self, index: int, value: Value, reached: bool) -> int:
        """Cover the value of the ``$x`` argument ``index`` of a call of itself, as :meth:`cover_input`."""
        argument = self.arguments[index]
        if argument.value is None:
            raise TypeError(f"parameter {index} is a filter parameter")
        covered, cost = self._covered(value, argument.value, reached)
        self.arguments[index] = argument._replace(value=covered)
        return cost

    def passes_on(self, index: int, node: SyntaxNode, env: Scope) -> bool:
        """Whether a call of itself gives parameter ``index`` the filter the context binds, or the body applies none.

        ``node`` is the call's argument, in the call's scope ``env``.
        """
        if not self._filters[index]:
            return True
        if node.kind != "local_call" or node.children:
            return False
        bound = env.function(f"{node.name}/0")
        context = self.arguments[index]
        return bound is not None and bound.body is context.node and bound.scope is context.env

    def forget_filter(self, index: int, reached: bool) -> Argument | None:
        """Bind parameter ``index`` to :data:`UNKNOWN_FILTER` where ``reached``; give the argument it bound before.

        ``None`` when it binds that filter already or no run reaches the call.
        """
        argument = self.arguments[index]
        if not reached or argument.node is UNKNOWN_FILTER:
            return None
        self.arguments[index] = argument._replace(node=UNKNOWN_FILTER, env=self.closure.scope)
        self.grown = True
        return argument

    def take(self, value: Value) -> bool:
        """Add an evaluation's ``value`` to the summary; give whether it grew."""
        held = {alt.read for alt in self.output}
        output = set(self.output)
        for alt in value:
            summarised = self._summarised(alt)
            if self._taken and summarised.origin is not None and summarised.read not in held:
                self._consume(frozenset({alt}))
                summarised = _computed(summarised)
            output.add(summarised)
        self._taken = True
        grown = len(output) > len(self.output)
        self.output = frozenset(output)
        return grown

    def _covered(self, value: Value, context: Value, reached: bool) -> tuple[Value, int]:
        added: set[Alt] = set()
        for alt in value:
            if _covers(context, alt):
                continue
            self._consume(frozenset({alt}))
            computed = _computed(alt)
            if reached and not _covers(context, computed):
                added.add(computed)
        cost = len(value) * len(context)
        if not added:
            return context, cost
        self.grown = True
        return context | added, cost

    def _summarised(self, alt: Alt) -> Alt:
        """``alt`` with every number the fixpoint made held as :data:`_MADE`."""
        copy = alt.copy
        if copy > self._at.copies:
            copy = _MADE
            self.numbered = True
        if alt.origin is None:
            return alt._replace(copy=copy)
        return alt._replace(origin=tuple(self._step(step) for step in alt.origin), copy=copy)

    def _step(self, step: PathSegment) -> PathSegment:
        if isinstance(step, ElementStep) and step.binding > self._at.bindings:
            self.numbered = True
            return ElementStep(step.index, _MADE)
        return step


class Recursions:
    """The fixpoints of the calls open of defs whose bodies call themselves."""

    def __init__(
        self,
        memo: CallMemo,
        numbering: Callable[[], Numbering],
        advance: Callable[[Numbering], None],
        consume: Callable[[Value], None],
        findings: Callable[[], tuple[int, ...]],
        drop_findings: Callable[[tuple[int, ...]], None],
    ) -> None:
        """Fixpoints of one analysis.

        ``numbering`` and ``advance`` are the analysis's numbering; ``consume`` reads a value whole; ``findings`` marks
        the findings held so far and ``drop_findings`` drops those found after a mark.
        """
        self._memo = memo
        self._numbering = numbering
        self._advance = advance
        self._consume = consume
        self._findings = findings
        self._drop_findings = drop_findings
        self._open: dict[int, list[Summary]] = {}
        self._calls_itself: dict[int, bool] = {}

    def settle(self, closure: Closure, v: Value, arguments: tuple[Argument, ...], body: Body) -> Value:
        """The value of the call of ``closure`` on ``v`` with ``arguments``, its ``body`` evaluated to its fixpoint."""
        if not self._recursive(closure):
            return body(v, arguments)
        filters = self._memo.applied_as_filters(closure)
        summary = Summary(closure, v, arguments, filters, self._numbering(), self._consume)
        summaries = self._open.setdefault(id(closure), [])
        summaries.append(summary)
        mark = self._findings()
        try:
            with self._memo.unsettled(summary):
                while True:
                    summary.used = summary.grown = False
                    value = body(summary.input, tuple(summary.arguments))
                    if not summary.used or not (summary.take(value) or summary.grown):
                        return value
                    self._drop_findings(mark)
        finally:
            summaries.pop()
            if not summaries:
                del self._open[id(closure)]

    def summary(self, closure: Closure) -> Summary:
        """The fixpoint open of ``closure``: a call of itself is evaluated only inside its body."""
        return self._open[id(closure)][-1]

    def use(self, summary: Summary) -> Value:
        """The value a call of itself yields: the summary, the numbers the fixpoint made numbered anew."""
        self._memo.depends(summary)
        summary.used = True
        if not summary.numbered:
            return summary.output
        self._advance(Numbering(1, 1))
        fresh = self._numbering()
        return frozenset(_numbered(alt, fresh) for alt in summary.output)

    def _recursive(self, closure: Closure) -> bool:
        """Whether ``closure``'s body holds a call of a def by itself, which may be of this def."""
        recursive = self._calls_itself.get(id(closure.body))
        if recursive is None:
            recursive = any(node.kind == "recursive_call" for node in walk(closure.body))
            self._calls_itself[id(closure.body)] = recursive
        return recursive


def _covers(context: Value, alt: Alt) -> bool:
    """Whether ``context`` holds ``alt`` or an alternative of the same read that allows its category and scalar."""
    if alt in context:
        return True
    return any(
        held.origin == alt.origin
        and held.copy == alt.copy
        and held.category in ("any", alt.category)
        and (held.constant is None or (type(held.constant) is type(alt.constant) and held.constant == alt.constant))
        for held in context
    )


def _computed(alt: Alt) -> Alt:
    """``alt`` as a computed value of its category and scalar."""
    return Alt(alt.category, None, constant=alt.constant)


def _numbered(alt: Alt, fresh: Numbering) -> Alt:
    """``alt`` with :data:`_MADE` numbered ``fresh``."""
    copy = fresh.copies if alt.copy == _MADE else alt.copy
    if alt.origin is None:
        return alt._replace(copy=copy)
    origin = tuple(
        ElementStep(step.index, fresh.bindings) if isinstance(step, ElementStep) and step.binding == _MADE else step
        for step in alt.origin
    )
    return alt._replace(origin=origin, copy=copy)
