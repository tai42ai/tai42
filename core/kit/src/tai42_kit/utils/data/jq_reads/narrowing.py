r"""Narrowing of the jq type analysis: what an ``if`` condition tells about a value in the branches it guards.

A refinement (:class:`Refinement`) maps a read to the categories the value it reached may have, or says that no run
reaches the part of the program it holds in. The evaluator evaluates a condition once and hands each part's value to
the functions here, which give where the condition holds and where it fails (:class:`Condition`); nothing here
evaluates. A tested value is refined only when it is one value where the test starts: all of its alternatives were
reached by one read, and each iteration in that read is an element bound before the test
(:meth:`Narrowing.iteration_step`), the element a pipe or an ``as`` is on. A read that iterates inside the test reads
every element, and the refinement of one of them tells nothing of another: a later iteration of the same path, or a
variable bound by another iteration, is another binding and is not refined. A read off the copy an assignment made is
another read than the same path off the program's own input
(:attr:`~tai42_kit.utils.data.jq_reads.values.Alt.copy`), so a test on one refines nothing of the other.
The conditions are:

- ``type == "<category>"`` (also ``X | type``, and ``!=``): the value is that category where the condition holds,
  any other category where it fails (:meth:`Narrowing.comparison`);
- ``== null`` (and ``!=``) on the value itself: ``null`` where it holds, anything else where it fails;
- the value as the condition (truthiness, :meth:`Narrowing.truthiness`): not ``null`` where it holds; ``null`` or a
  boolean where it fails, so a value that may be neither never fails; the left side of ``//`` is refined the same way
  where its right side runs, which is where it yields no output but ``null`` or ``false``: a value that is one value
  yields exactly one output;
- a scalar literal as the condition (:meth:`Narrowing.literal`): ``false`` and ``null`` never hold and any other
  literal never fails, so the branch it rules out is one no run takes (:data:`NO_RUN`), and nothing is refined in
  the branch it takes. A string with ``\(...)`` interpolation, a format string, an array construction ``[...]`` and
  an object construction yield only truthy values, so they never fail;
- the left side of ``//`` that always yields an output jq takes as true
  (:func:`~tai42_kit.utils.data.jq_reads.outputs.yields_truthy`), or always yields one and may be no
  ``null`` and no boolean, leaves its right side to no run (:meth:`Narrowing.falsy`).

Conditions joined by ``and``, ``or`` and ``not`` combine the refinements of what they join:

- ``A and B`` holds where both hold and fails where one fails; ``B`` runs only where ``A`` holds, so it is read where
  ``A``'s refinement holds. ``A or B`` fails where both fail and holds where one holds; ``B`` runs only where ``A``
  fails (:meth:`Narrowing.junction`). Where one of two refinements holds, a read is refined only when both refine
  it, to the categories either allows; a refinement no run reaches leaves the other;
- ``X | not`` (and ``not`` on the value itself) holds where ``X`` fails and fails where it holds.

Any other pipe in the condition narrows by its last stage, read on the earlier stages' result; an iteration in the
earlier stages binds the element the last stage tests, which is refined inside the condition and nowhere after it
(:meth:`Narrowing.scoped`). A refinement allows only the categories the tested value may have, so a branch whose
refinement allows none of them for some read is a branch no run takes (:meth:`Narrowing.unreachable`). Inside a
refined part of the program every value the evaluation produces is restricted: an alternative of a refined read keeps
its category when the refinement allows it, an unknown one takes the single allowed category, and any other is
dropped.
"""

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Final, NamedTuple

from tai42_kit.utils.data.jq_reads.outputs import yields, yields_truthy
from tai42_kit.utils.data.jq_reads.paths import ElementStep
from tai42_kit.utils.data.jq_reads.syntax import literal_value
from tai42_kit.utils.data.jq_reads.syntax_node import BINDING_STAGES, SyntaxNode
from tai42_kit.utils.data.jq_reads.values import CONCRETE_CATEGORIES, TRUTHY_CATEGORIES, Alt, Read, Value

__all__ = [
    "EQUALITY_OPERATORS",
    "EVERYWHERE",
    "JUNCTION_OPERATORS",
    "NO_RUN",
    "Condition",
    "Narrowing",
    "Operand",
    "Refinement",
    "computes_type",
    "is_not",
]

EQUALITY_OPERATORS: Final = frozenset({"==", "!="})
"""The jq operators that compare two values for equality."""
JUNCTION_OPERATORS: Final = frozenset({"and", "or"})
"""The jq operators that join two conditions; the right one runs only where the left one has not decided."""
_NOT_NULL: Final = CONCRETE_CATEGORIES - {"null"}
_FALSY: Final = frozenset({"null", "boolean"})


@dataclass(frozen=True)
class Refinement:
    """What holds in a part of the program: the categories each refined read may have, and whether a run reaches it."""

    allowed: Mapping[Read, frozenset[str]] = field(default_factory=dict)
    """The categories each refined read may have."""
    runs: bool = True
    """Whether a run may reach the part; ``False`` for a part a literal condition rules out."""


EVERYWHERE: Final = Refinement()
"""The refinement that tells nothing."""
NO_RUN: Final = Refinement(runs=False)
"""The refinement of a part of the program no run reaches. It restricts no value read there."""


class Condition(NamedTuple):
    """A condition's value, and what it refines where it holds and where it fails."""

    value: Value
    holds: Refinement
    fails: Refinement


class Operand(NamedTuple):
    """An operand of a comparison: its syntax, its value, and the value whose jq ``type`` it computes, if it does."""

    node: SyntaxNode
    value: Value
    type_subject: Value | None


class Narrowing:
    """The refinement in force where the evaluation is, and the refinements a condition gives."""

    def __init__(self) -> None:
        """Narrow nothing until a refinement is entered."""
        self._allowed: dict[Read, frozenset[str]] = {}
        self._emptied = 0
        self._no_run = 0
        self._bindings = 0

    def iteration_step(self) -> ElementStep:
        """The step of one evaluation of an iteration: its elements are a binding no other evaluation shares."""
        self._bindings += 1
        return ElementStep(binding=self._bindings)

    def advance(self, count: int) -> None:
        """Count ``count`` bindings as made: those of an evaluation replayed rather than run again."""
        self._bindings += count

    @property
    def bound(self) -> int:
        """The bindings made so far: taken before a test is evaluated, the bindings in force where it starts."""
        return self._bindings

    @property
    def state(self) -> tuple[frozenset[tuple[Read, frozenset[str]]], bool]:
        """All an evaluation starting here reads of the narrowing: the refinement in force, and whether a run reaches.

        The bindings made so far are not part of it: an evaluation compares only the bindings it makes with each
        other, and every one it makes is later than all it is given.
        """
        return frozenset(self._allowed.items()), self.reaches

    @staticmethod
    def compose(first: Refinement, second: Refinement) -> Refinement:
        """Both refinements at once: a read refined by both may have only the categories both allow."""
        if not second.allowed:
            return first if second.runs else Refinement(first.allowed, runs=False)
        merged = dict(first.allowed)
        for read, allowed in second.allowed.items():
            merged[read] = merged[read] & allowed if read in merged else allowed
        return Refinement(merged, runs=first.runs and second.runs)

    @contextmanager
    def within(self, refinement: Refinement) -> Iterator[None]:
        """Evaluate, inside the block, where ``refinement`` holds too.

        The refinement in force is changed in place, only for the reads ``refinement`` names, and given back on
        leaving: entering costs the size of ``refinement``, never the size of the refinement already in force.
        """
        enclosing = [(read, self._allowed.get(read)) for read in refinement.allowed]
        for read, allowed in refinement.allowed.items():
            previous = self._allowed.get(read)
            self._set(read, allowed if previous is None else previous & allowed)
        if not refinement.runs:
            self._no_run += 1
        try:
            yield
        finally:
            if not refinement.runs:
                self._no_run -= 1
            for read, previous in reversed(enclosing):
                self._set(read, previous)

    def _set(self, read: Read, allowed: frozenset[str] | None) -> None:
        """Make ``allowed`` the categories ``read`` may have in force, or lift its refinement when ``None``."""
        current = self._allowed.get(read)
        if current is not None and not current:
            self._emptied -= 1
        if allowed is None:
            del self._allowed[read]
            return
        self._allowed[read] = allowed
        if not allowed:
            self._emptied += 1

    @property
    def reaches(self) -> bool:
        """Whether a run may reach where the evaluation is: no refinement in force rules it out."""
        return not self._no_run and not self._emptied

    @staticmethod
    def unreachable(refinement: Refinement) -> bool:
        """Whether no run reaches the part of the program ``refinement`` holds in: a read may have no category."""
        return not refinement.runs or any(not allowed for allowed in refinement.allowed.values())

    @property
    def active(self) -> bool:
        """Whether a refinement restricts values."""
        return bool(self._allowed)

    def refine(self, value: Value) -> Value:
        """``value`` restricted by the refinement in force."""
        refined = self._allowed
        if not refined:
            return value
        out: set[Alt] = set()
        for alt in value:
            read = alt.read
            allowed = refined.get(read) if read is not None else None
            if allowed is None or alt.category in allowed:
                out.add(alt)
            elif alt.category == "any":
                out.add(alt._replace(category=next(iter(allowed))) if len(allowed) == 1 else alt)
        return frozenset(out)

    @staticmethod
    def truthiness(value: Value, bound: int) -> tuple[Refinement, Refinement]:
        """What ``value`` as a condition refines: not ``null`` where it holds, ``null`` or a boolean where it fails.

        A value that may be no ``null`` and no boolean never fails. ``bound`` is :attr:`bound` taken before the test
        started.
        """
        if all(alt.category in TRUTHY_CATEGORIES for alt in value):
            return EVERYWHERE, NO_RUN
        read = _tested_read(value, bound)
        if read is None:
            return EVERYWHERE, EVERYWHERE
        return Refinement({read: _possible(value, _NOT_NULL)}), Refinement({read: _possible(value, _FALSY)})

    @staticmethod
    def literal(node: SyntaxNode) -> tuple[Refinement, Refinement] | None:
        """Where the literal or constructor ``node`` as an ``if`` condition holds and fails, else ``None``."""
        return _literal_refinements(node)

    @staticmethod
    def right_side(junction: SyntaxNode, left: Condition) -> Refinement:
        """Where the right operand of the ``and`` / ``or`` ``junction`` runs.

        That is where ``left`` holds for ``and``, and where it fails for ``or``.
        """
        return left.holds if junction.name == "and" else left.fails

    @classmethod
    def junction(cls, junction: SyntaxNode, left: Condition, right: Condition | None) -> tuple[Refinement, Refinement]:
        """``A and B`` holds where both hold, ``A or B`` fails where both fail.

        ``right`` is ``None`` where ``B`` never runs, and then the junction decides as ``A`` does.
        """
        if right is None:
            return left.holds, left.fails
        if junction.name == "and":
            return cls.compose(left.holds, right.holds), _either(left.fails, cls.compose(left.holds, right.fails))
        return _either(left.holds, cls.compose(left.fails, right.holds)), cls.compose(left.fails, right.fails)

    @staticmethod
    def comparison(op: str, operands: Sequence[Operand], bound: int) -> tuple[Refinement, Refinement]:
        """What the comparison ``op`` of the two ``operands`` refines where it holds and where it fails.

        ``bound`` is :attr:`bound` taken before the test started.
        """
        if op not in EQUALITY_OPERATORS:
            return EVERYWHERE, EVERYWHERE
        left, right = operands
        for tested, other in ((left, right), (right, left)):
            literal = literal_value(other.node)
            if literal is None:
                continue
            if tested.type_subject is not None:
                if literal.category != "string" or literal.value not in CONCRETE_CATEGORIES:
                    return EVERYWHERE, EVERYWHERE
                subject, allowed = tested.type_subject, frozenset({literal.value})
            elif literal.category == "null":
                subject, allowed = tested.value, frozenset({"null"})
            else:
                continue
            read = _tested_read(subject, bound)
            if read is None:
                return EVERYWHERE, EVERYWHERE
            equal = Refinement({read: _possible(subject, allowed)})
            unequal = Refinement({read: _possible(subject, CONCRETE_CATEGORIES - allowed)})
            return (equal, unequal) if op == "==" else (unequal, equal)
        return EVERYWHERE, EVERYWHERE

    @staticmethod
    def scoped(condition: Condition, bound: int) -> Condition:
        """``condition`` as it is seen where the test started.

        A read of an element bound after ``bound``, inside the condition, is refined nowhere outside it.
        """

        def outside(refinement: Refinement) -> Refinement:
            kept = {read: allowed for read, allowed in refinement.allowed.items() if _bound_by(read, bound)}
            return refinement if len(kept) == len(refinement.allowed) else Refinement(kept, refinement.runs)

        return Condition(condition.value, outside(condition.holds), outside(condition.fails))

    @staticmethod
    def falsy(node: SyntaxNode, value: Value, *, bound: int) -> Refinement:
        """What it refines that ``node``, whose value is ``value``, yields no output but ``null`` or ``false``.

        That is where the right side of ``//`` runs. No run reaches it when ``node`` always yields an output jq takes
        as true (:func:`yields_truthy`), or always yields one and every category of ``value`` is one jq takes as true.
        Otherwise only a value that is one value where the test starts yields exactly one output, so only its read is
        refined; ``bound`` is :attr:`bound` taken before ``value`` was evaluated.
        """
        if yields_truthy(node) or (value and yields(node) and all(alt.category in TRUTHY_CATEGORIES for alt in value)):
            return NO_RUN
        read = _tested_read(value, bound)
        if read is None:
            return EVERYWHERE
        return Refinement({read: _possible(value, _FALSY)})


def _literal_refinements(node: SyntaxNode) -> tuple[Refinement, Refinement] | None:
    r"""Where the literal or constructor ``node`` as an ``if`` condition holds and fails, or ``None`` when undecided.

    A literal value yields exactly one output: ``false`` and ``null`` never take the truthy side and any other literal
    value never takes the falsy side, so the side it never takes is one no run reaches (:data:`NO_RUN`), and nothing
    is refined on the side it takes. An array construction (``[]`` included) yields exactly one array and the empty
    object exactly one object, both truthy, so they never take the falsy side. A string with ``\(...)`` interpolation,
    a format string, or an object construction with entries yields one value per output of what it holds, maybe none,
    each of them truthy: it never takes the falsy side either.
    """
    if node.kind in ("collect", "object") or (node.kind == "literal" and not node.name):
        return EVERYWHERE, NO_RUN
    literal = literal_value(node)
    if literal is None:
        return None
    if literal.category == "string" and not literal.known:
        return EVERYWHERE, NO_RUN
    truthy = literal.category != "null" and literal.value is not False
    return (EVERYWHERE, NO_RUN) if truthy else (NO_RUN, EVERYWHERE)


def _either(first: Refinement, second: Refinement) -> Refinement:
    """Where one of the two refinements holds: a read refined by both may have the categories either allows.

    A read only one of them refines may have any category there; a refinement no run reaches leaves the other.
    """
    if Narrowing.unreachable(first):
        return second
    if Narrowing.unreachable(second):
        return first
    return Refinement(
        {read: first.allowed[read] | second.allowed[read] for read in first.allowed.keys() & second.allowed.keys()}
    )


def is_not(node: SyntaxNode) -> bool:
    """Whether ``node`` is jq's ``not`` on its input."""
    return node.kind == "call" and node.name == "not" and not node.children


def computes_type(node: SyntaxNode) -> bool:
    """Whether ``node`` computes the jq ``type`` of a value: ``type``, or a binding-free pipe whose last stage does."""
    if node.kind == "call":
        return node.name == "type" and not node.children
    return (
        node.kind == "pipe"
        and not any(stage.kind in BINDING_STAGES for stage in node.children)
        and computes_type(node.children[-1])
    )


def _possible(subject: Value, allowed: frozenset[str]) -> frozenset[str]:
    """The categories of ``allowed`` that ``subject`` may have."""
    categories = {alt.category for alt in subject}
    return allowed if "any" in categories else allowed & categories


def _bound_by(read: Read, bound: int) -> bool:
    """Whether every iteration in ``read`` is an element of one of the first ``bound`` bindings."""
    return not any(isinstance(step, ElementStep) and step.binding > bound for step in read[0])


def _tested_read(value: Value, bound: int) -> Read | None:
    """The read of the tested ``value`` when it is one value where the test starts, else ``None``.

    That is when every alternative of ``value`` was reached by one read, and each iteration in that read is an element
    of a binding in force where the test starts, one of the first ``bound``: an iteration evaluated by the test reads
    every element.
    """
    reads = {alt.read for alt in value}
    if len(reads) != 1:
        return None
    (read,) = reads
    if read is None or not _bound_by(read, bound):
        return None
    return read
