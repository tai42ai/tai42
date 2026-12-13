"""The call memo of the jq type analysis: a def's body evaluated once per distinct call, its effects replayed after.

A call's body (:func:`~tai42_kit.utils.data.jq_reads.functions.call`) is evaluated from its function, its input, the
arguments it binds and the narrowing in force where the call is
(:attr:`~tai42_kit.utils.data.jq_reads.narrowing.Narrowing.state`), and nothing else: the function's scope and each
argument's scope are fixed by their identity, a ``$x`` argument by its value. A call is keyed by exactly those: a
filter argument by its syntax node and the caller's scope, a ``$x`` argument by its value, and by its node and scope
too where the body also applies it as the filter ``x``.

The first evaluation of a call is recorded as a :class:`Trace`: its value, how many iteration bindings and assignment
copies it numbered, and the set of effects a replay must tell again. Those are of two kinds. Each index failure and
constant comparison it found where a run reaches, since a part no run reaches drops the findings it holds where it
ends, so one told before may be gone; one found where no run reaches is dropped where that part ends, so it is no
effect of the call. And each read it told the recorder (:class:`TracedReads`) that carries a binding or copy number
the evaluation made, since a replay numbers its own anew and so reads those elements and copies again. Every other
read is a fact already told, which the recorder and the read listener keep as a set, so a replay tells it not again.
The effects of a call are gathered, each once, while it is open, those of the calls inside it, evaluated or replayed,
among them. The narrowing's refinement is entered and left inside the body, so it is no effect either; the bindings
it numbers are.

A call made again with the same key replays its trace instead of evaluating the body: the bindings and copies it made
are numbered after those made since, every number the trace made moved by the same amount in its value and its
effects, and each effect is told again, through the same doors, where the call is, so the read listener, an enclosing
call being recorded and the end of a part no run reaches see what a new evaluation would add for them. A replay is
charged the size of its trace. The failures and comparisons a trace holds are those left after the parts no run
reaches inside the call dropped theirs; a replay adds them where the call is, so only the parts enclosing the call
drop any of them again.

The memo lives for one analysis: one program under one typing. Every object a key names by identity is held by the
entry, so no identity is reused while the memo lives.
"""

from collections.abc import Callable, Hashable, Iterator, Mapping
from typing import Final, NamedTuple

from tai42_kit.utils.data.jq_reads.facts import ReadSet
from tai42_kit.utils.data.jq_reads.functions import Argument, Closure
from tai42_kit.utils.data.jq_reads.narrowing import Narrowing
from tai42_kit.utils.data.jq_reads.paths import ElementStep, PathSegment
from tai42_kit.utils.data.jq_reads.recorder import ReadRecorder
from tai42_kit.utils.data.jq_reads.syntax_node import SyntaxNode
from tai42_kit.utils.data.jq_reads.values import Alt, Origin, Value

__all__ = ["CallMemo", "Numbering", "Trace", "TracedReads"]

Effect = tuple[Callable[..., None], tuple[object, ...]]
"""An effect of an evaluation: the door it went through and what it was told."""

_EffectKey = tuple[Callable[..., None], tuple[object, ...]]


class Numbering(NamedTuple):
    """How many iteration bindings and assignment copies the analysis has numbered."""

    bindings: int
    copies: int


class Trace(NamedTuple):
    """The recorded evaluation of a call: what it yields, what it numbered and the effects a replay tells again."""

    value: Value
    at: Numbering
    """The numbering when the evaluation started: every binding or copy number above it is one the evaluation made."""
    made: Numbering
    effects: tuple[Effect, ...]

    @property
    def size(self) -> int:
        """The steps a replay of the trace is charged."""
        return 1 + len(self.value) + len(self.effects)


class _Entry(NamedTuple):
    trace: Trace
    held: tuple[object, ...]
    """The objects the key names by identity."""


_NONE_MADE: Final = Numbering(0, 0)


class _Effects:
    """The effects told while a call is open, each once: the findings, and the reads."""

    def __init__(self) -> None:
        self.findings: dict[_EffectKey, Effect] = {}
        self.reads: dict[_EffectKey, Effect] = {}

    def update(self, inner: "_Effects") -> None:
        """Add the effects of a call made inside this one."""
        self.findings.update(inner.findings)
        self.reads.update(inner.reads)


class CallMemo:
    """The calls of one analysis evaluated so far, by key, and the effects of the calls open."""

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
        self._open: list[_Effects] = []
        self._filters: dict[int, tuple[bool, ...]] = {}

    def finding(self, door: Callable[..., None], finding: object) -> None:
        """Hold ``door(finding)``, a failure or comparison found where a run reaches, for the calls open."""
        if self._open:
            self._open[-1].findings[(door, (finding,))] = (door, (finding,))

    def read(self, door: Callable[..., None], *told: object) -> None:
        """Hold ``door(*told)``, a read told the recorder, for the calls open."""
        if self._open:
            self._open[-1].reads[(door, _frozen(told))] = (door, told)

    def call(self, closure: Closure, v: Value, arguments: tuple[Argument, ...], body: Callable[[], Value]) -> Value:
        """The value of the call of ``closure`` on ``v`` with ``arguments``: ``body`` evaluated, or its trace replayed.

        This is the ``apply`` of :func:`~tai42_kit.utils.data.jq_reads.functions.call`.
        """
        filters = self._applied_as_filters(closure)
        key = (
            id(closure),
            v,
            tuple(_argument_key(argument, applied) for argument, applied in zip(arguments, filters, strict=True)),
            self._narrowing.state,
        )
        entry = self._entries.get(key)
        if entry is not None:
            return self._replay(entry.trace)
        at = self._numbering()
        self._open.append(_Effects())
        try:
            value = body()
        finally:
            told = self._open.pop()
        if self._open:
            self._open[-1].update(told)
        now = self._numbering()
        made = Numbering(now.bindings - at.bindings, now.copies - at.copies)
        numbers = _Numbers(at)
        effects = (*told.findings.values(), *(read for read in told.reads.values() if numbers.carried(read[1])))
        held = (closure, *(argument.env for argument in arguments))
        self._entries[key] = _Entry(Trace(value, at, made, effects), held)
        return value

    def _replay(self, trace: Trace) -> Value:
        self._charge(trace.size)
        now = self._numbering()
        self._advance(trace.made)
        if not any(trace.made):
            for door, told in trace.effects:
                door(*told)
            return trace.value
        numbers = _Numbers(trace.at, Numbering(now.bindings - trace.at.bindings, now.copies - trace.at.copies))
        for door, told in trace.effects:
            door(*numbers.objects(told))
        return numbers.value(trace.value)

    def _applied_as_filters(self, closure: Closure) -> tuple[bool, ...]:
        """For each parameter of ``closure``, whether its body may apply it as a filter.

        Every filter parameter may, and a ``$x`` parameter whose name the body calls with no argument.
        """
        filters = self._filters.get(id(closure.body))
        if filters is None:
            called = {node.name for node in _nodes(closure.body) if node.kind == "local_call" and not node.children}
            filters = tuple(param.kind != "var" or param.text in called for param in closure.params)
            self._filters[id(closure.body)] = filters
        return filters


def _frozen(told: tuple[object, ...]) -> tuple[object, ...]:
    """``told`` as a key: the reads a modelled call makes, the one mapping a door is told, as the set of its items."""
    return tuple(frozenset(item.items()) if isinstance(item, Mapping) else item for item in told)


def _argument_key(argument: Argument, applied: bool) -> Hashable:
    """What of ``argument`` the body depends on: its value, and its syntax and scope where it is ``applied``."""
    if not applied:
        return argument.value
    return argument.value, id(argument.node), id(argument.env)


def _nodes(node: SyntaxNode) -> Iterator[SyntaxNode]:
    pending = [node]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(node.children)
        pending.extend(child for group in node.extra for child in group)


class _Numbers:
    """The binding and copy numbers above ``at`` in a value or in what a door is told: the numbers an evaluation made.

    Each is moved by ``by`` where the shape is rebuilt, which is how a replay numbers anew what its trace made.
    """

    def __init__(self, at: Numbering, by: Numbering = _NONE_MADE) -> None:
        self._at = at
        self._by = by
        self._found = False

    def carried(self, told: tuple[object, ...]) -> bool:
        """Whether ``told`` carries a number above ``at``."""
        self._found = False
        self.objects(told)
        return self._found

    def value(self, value: Value) -> Value:
        return frozenset(self._alt(alt) for alt in value)

    def objects(self, told: tuple[object, ...]) -> tuple[object, ...]:
        return tuple(self._object(item) for item in told)

    def _object(self, item: object) -> object:
        if isinstance(item, frozenset):
            return frozenset(self._object(alt) for alt in item)
        if isinstance(item, Alt):
            return self._alt(item)
        if isinstance(item, ElementStep):
            return self._step(item)
        if type(item) is tuple:
            return self._origin(item)
        if isinstance(item, Mapping):
            return {key: self._object(entry) for key, entry in item.items()}
        return item

    def _alt(self, alt: Alt) -> Alt:
        copy = alt.copy
        if copy > self._at.copies:
            self._found = True
            copy += self._by.copies
        origin = None if alt.origin is None else self._origin(alt.origin)
        return Alt(alt.category, origin, copy)

    def _origin(self, origin: Origin) -> Origin:
        return tuple(self._step(step) for step in origin)

    def _step(self, step: PathSegment) -> PathSegment:
        if isinstance(step, ElementStep) and step.binding > self._at.bindings:
            self._found = True
            return ElementStep(step.index, step.binding + self._by.bindings)
        return step


class TracedReads:
    """The recorder of a program's reads, each read it is told also held for the calls open (:meth:`CallMemo.read`)."""

    def __init__(self, recorder: ReadRecorder, memo: CallMemo) -> None:
        """Tell ``recorder`` and ``memo`` every read."""
        self._recorder = recorder
        self._memo = memo

    def read_set(self) -> ReadSet:
        """The reads recorded (:meth:`ReadRecorder.read_set`)."""
        return self._recorder.read_set()

    def is_whole_source(self, alt: Alt) -> bool:
        """:meth:`ReadRecorder.is_whole_source`: a question of the typing, no read."""
        return self._recorder.is_whole_source(alt)

    def record_variable(self, root: str) -> None:
        """:meth:`ReadRecorder.record_variable`."""
        self._memo.read(self.record_variable, root)
        self._recorder.record_variable(root)

    def record_variable_reads(self, reads: Mapping[str, PathSegment]) -> None:
        """:meth:`ReadRecorder.record_variable_reads`."""
        self._memo.read(self.record_variable_reads, reads)
        self._recorder.record_variable_reads(reads)

    def consume(self, value: Value) -> None:
        """:meth:`ReadRecorder.consume`."""
        self._memo.read(self.consume, value)
        self._recorder.consume(value)

    def record_path_target(self, value: Value, path_input: Value) -> None:
        """:meth:`ReadRecorder.record_path_target`."""
        self._memo.read(self.record_path_target, value, path_input)
        self._recorder.record_path_target(value, path_input)

    def record_reach(self, origin: Origin | None, *steps: PathSegment) -> None:
        """:meth:`ReadRecorder.record_reach`."""
        self._memo.read(self.record_reach, origin, *steps)
        self._recorder.record_reach(origin, *steps)

    def record_element(self, origin: Origin | None) -> None:
        """:meth:`ReadRecorder.record_element`."""
        self._memo.read(self.record_element, origin)
        self._recorder.record_element(origin)

    def record_key(self, origin: Origin, key: str) -> None:
        """:meth:`ReadRecorder.record_key`."""
        self._memo.read(self.record_key, origin, key)
        self._recorder.record_key(origin, key)
