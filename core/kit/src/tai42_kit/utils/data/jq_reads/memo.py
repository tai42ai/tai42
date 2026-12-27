"""The call memo of the jq read analysis: a def's body evaluated once per distinct call, its value replayed after.

A call's body (:func:`~tai42_kit.utils.data.jq_reads.functions.call`) is evaluated from its function, its input, the
arguments it binds and the narrowing in force where the call is on what its body can read
(:meth:`~tai42_kit.utils.data.jq_reads.narrowing.Narrowing.state`: the variables of the function's scope and of the
scopes of the filters it applies), and nothing else: the function's scope and each
argument's scope are fixed by their identity, a ``$x`` argument by its value. A call is keyed by exactly those: a
filter argument by its syntax node and the caller's scope, a ``$x`` argument by its value, and by its node and scope
too where the body also applies it as the filter ``x``.

The first evaluation of a call is recorded as a :class:`Trace`: its value, and how many iteration bindings and
assignment copies it numbered. A call made again with the same key replays its trace instead of evaluating the body:
the bindings and copies it made are numbered after those made since, every number the trace made moved by the same
amount in its value. A replay tells no read again: the recorder keeps the paths read, of which neither a binding nor a
copy is a part (:mod:`~tai42_kit.utils.data.jq_reads.recorder`), so the first evaluation told all a replay would. The
narrowing's refinement is entered and left inside the body; the bindings it numbers are what a call leaves behind. A
replay is charged the size of its trace.

A call that reads the summary of a recursive def still being settled
(:mod:`~tai42_kit.utils.data.jq_reads.recursion`), itself or through a call inside it, depends on more than its key:
its value holds that summary as one evaluation of the def's body left it. It is evaluated and not kept; once the
summary is settled, the calls that read it are kept again.

The memo lives for one analysis: one program over one set of sources. Every object a key names by identity is held by
the entry, so no identity is reused while the memo lives.
"""

from collections.abc import Callable, Hashable, Iterator
from contextlib import contextmanager
from typing import NamedTuple

from tai42_kit.utils.data.jq_reads.functions import Argument, Closure
from tai42_kit.utils.data.jq_reads.narrowing import Narrowing
from tai42_kit.utils.data.jq_reads.paths import ElementStep, PathSegment
from tai42_kit.utils.data.jq_reads.syntax_node import walk
from tai42_kit.utils.data.jq_reads.values import Alt, Origin, Value

__all__ = ["CallMemo", "Numbering", "Trace"]


class Numbering(NamedTuple):
    """How many iteration bindings and assignment copies the analysis has numbered."""

    bindings: int
    copies: int


class Trace(NamedTuple):
    """The recorded evaluation of a call: what it yields and what it numbered."""

    value: Value
    at: Numbering
    """The numbering when the evaluation started: every binding or copy number above it is one the evaluation made."""
    made: Numbering

    @property
    def size(self) -> int:
        """The steps a replay of the trace is charged."""
        return 1 + len(self.value)


class _Entry(NamedTuple):
    trace: Trace
    held: tuple[object, ...]
    """The objects the key names by identity."""


class CallMemo:
    """The calls of one analysis evaluated so far, by key, and the summaries the calls open read."""

    def __init__(
        self,
        narrowing: Narrowing,
        numbering: Callable[[], Numbering],
        advance: Callable[[Numbering], None],
        charge: Callable[[int], None],
    ) -> None:
        """A memo of no call yet; ``numbering`` gives the analysis's numbering, ``advance`` counts numbers as made."""
        self._narrowing = narrowing
        self._numbering = numbering
        self._advance = advance
        self._charge = charge
        self._entries: dict[Hashable, _Entry] = {}
        self._open: list[set[Hashable]] = []
        self._filters: dict[int, tuple[bool, ...]] = {}
        self._unsettled: set[Hashable] = set()

    @contextmanager
    def unsettled(self, summary: Hashable) -> Iterator[None]:
        """Inside the block, a call that reads ``summary`` (:meth:`depends`) is not kept."""
        self._unsettled.add(summary)
        try:
            yield
        finally:
            self._unsettled.discard(summary)

    def depends(self, summary: Hashable) -> None:
        """Note that the call open, and every call around it, read ``summary``."""
        if self._open:
            self._open[-1].add(summary)

    def call(self, closure: Closure, v: Value, arguments: tuple[Argument, ...], body: Callable[[], Value]) -> Value:
        """The value of the call of ``closure`` on ``v`` with ``arguments``: ``body`` evaluated, or its trace replayed.

        This is the ``apply`` of :func:`~tai42_kit.utils.data.jq_reads.functions.call`.
        """
        filters = self.applied_as_filters(closure)
        key = (
            id(closure),
            v,
            tuple(_argument_key(argument, applied) for argument, applied in zip(arguments, filters, strict=True)),
            self._narrowing.state(
                (
                    closure.scope,
                    *(argument.env for argument, applied in zip(arguments, filters, strict=True) if applied),
                )
            ),
        )
        entry = self._entries.get(key)
        if entry is not None:
            return self._replay(entry.trace)
        at = self._numbering()
        self._open.append(set())
        try:
            value = body()
        finally:
            read = self._open.pop() & self._unsettled
        if self._open:
            self._open[-1] |= read
        if read:
            return value
        now = self._numbering()
        made = Numbering(now.bindings - at.bindings, now.copies - at.copies)
        held = (closure, *(argument.env for argument in arguments))
        self._entries[key] = _Entry(Trace(value, at, made), held)
        return value

    def _replay(self, trace: Trace) -> Value:
        self._charge(trace.size)
        now = self._numbering()
        self._advance(trace.made)
        if not any(trace.made):
            return trace.value
        numbers = _Numbers(trace.at, Numbering(now.bindings - trace.at.bindings, now.copies - trace.at.copies))
        return numbers.value(trace.value)

    def applied_as_filters(self, closure: Closure) -> tuple[bool, ...]:
        """For each parameter of ``closure``, whether its body may apply it as a filter.

        Every filter parameter may, and a ``$x`` parameter whose name the body calls with no argument.
        """
        filters = self._filters.get(id(closure.body))
        if filters is None:
            called = {node.name for node in walk(closure.body) if node.kind == "local_call" and not node.children}
            filters = tuple(param.kind != "var" or param.text in called for param in closure.params)
            self._filters[id(closure.body)] = filters
        return filters


def _argument_key(argument: Argument, applied: bool) -> Hashable:
    """What of ``argument`` the body depends on: its value, and its syntax and scope where it is ``applied``."""
    if not applied:
        return argument.value
    return argument.value, id(argument.node), id(argument.env)


class _Numbers:
    """The binding and copy numbers above ``at`` in a value, those an evaluation made, each moved by ``by``.

    This is how a replay numbers anew what its trace made.
    """

    def __init__(self, at: Numbering, by: Numbering) -> None:
        self._at = at
        self._by = by

    def value(self, value: Value) -> Value:
        return frozenset(self._alt(alt) for alt in value)

    def _alt(self, alt: Alt) -> Alt:
        copy = alt.copy
        if copy > self._at.copies:
            copy += self._by.copies
        origin = None if alt.origin is None else self._origin(alt.origin)
        return alt._replace(origin=origin, copy=copy)

    def _origin(self, origin: Origin) -> Origin:
        return tuple(self._step(step) for step in origin)

    def _step(self, step: PathSegment) -> PathSegment:
        if isinstance(step, ElementStep) and step.binding > self._at.bindings:
            return ElementStep(step.index, step.binding + self._by.bindings)
        return step
