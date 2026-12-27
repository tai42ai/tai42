r"""Narrowing of the jq type analysis: what an ``if`` condition tells about a value in the branches it guards.

A refinement (:class:`Refinement`) maps a tested value's names to the categories the value may have, or says that no
run reaches the part of the program it holds in. The evaluator evaluates a condition once and hands each part's value
to the functions here, which give where the condition holds and where it fails (:class:`Condition`); nothing here
evaluates. A tested value (:class:`Tested`) is refined under each name it has where the test starts:

- a variable, by its binding (:class:`~tai42_kit.utils.data.jq_reads.functions.Binding`): ``$x`` is one value
  wherever its binding is in force, so every later read of that binding is refined, inside a def that captured it
  too; another binding of the same name is another variable;
- the input ``.`` (:attr:`Refinement.input`): the parts the condition guards run on the same input, so the input they
  are given is refined; a condition read on the result of a pipe's earlier stages refines that result, not the input,
  so nothing of it is refined outside the condition (:meth:`Narrowing.scoped`);
- the read that reached it, when all of its alternatives were reached by one read, and each iteration in that read
  is an element bound before the test (:meth:`Narrowing.iteration_step`), the element a pipe or an ``as`` is on. A
  read that iterates inside the test reads every element, and the refinement of one of them tells nothing of
  another: a later iteration of the same path, or a variable bound by another iteration, is another binding and is
  not refined. A read off the copy an assignment made is another read than the same path off the program's own
  input (:attr:`~tai42_kit.utils.data.jq_reads.values.Alt.copy`), so a test on one refines nothing of the other.

The conditions are:

- ``==`` / ``!=`` of two values the analysis knows to be equal on every run, or on none
  (:func:`~tai42_kit.utils.data.jq_reads.values.equality`): the side the comparison never takes is one no run reaches
  (:data:`NO_RUN`), and nothing is refined on the side it takes;
- ``type == "<category>"`` (also ``X | type``, and ``!=``), the category a known string: the value is that category
  where the condition holds, any other category where it fails (:meth:`Narrowing.comparison`);
- ``==`` a value that is only ever ``null`` (and ``!=``), on the value itself: ``null`` where it holds, anything else
  where it fails;
- the value as the condition (truthiness, :meth:`Narrowing.truthiness`): a value whose every alternative jq takes as
  true (:func:`~tai42_kit.utils.data.jq_reads.values.truth`) never fails, and one whose every alternative it takes as
  false never holds, the side it never takes a part no run reaches; otherwise it is not ``null`` where it holds, and
  ``null`` or a boolean where it fails. A literal, a string with ``\(...)`` interpolation, a format string, an array
  construction ``[...]`` and an object construction are values jq takes as true or as false on every run;
- the left side of ``//``: refined as a falsy condition where its right side runs, which is where it yields no
  output but ``null`` or ``false``, when it is one value and always yields it: one that may give no output tells
  nothing of the value it reads. A left side that always yields an output jq takes as true
  (:func:`~tai42_kit.utils.data.jq_reads.outputs.yields_truthy`), or always yields one and may be no ``null`` and no
  boolean, leaves its right side to no run (:meth:`Narrowing.falsy`);
- ``IN``, a test whether an output of one value equals an output of another: the side it never takes is one no run
  reaches when the two decide it (:meth:`Narrowing.membership`), and nothing is refined on the side it takes.

Conditions joined by ``and``, ``or`` and ``not`` combine the refinements of what they join:

- ``A and B`` holds where both hold and fails where one fails; ``B`` runs only where ``A`` holds, so it is read where
  ``A``'s refinement holds. ``A or B`` fails where both fail and holds where one holds; ``B`` runs only where ``A``
  fails (:meth:`Narrowing.junction`). Where one of two refinements holds, a name is refined only when both refine
  it, to the categories either allows; a refinement no run reaches leaves the other;
- ``X | not`` (and ``not`` on the input itself) holds where ``X`` fails and fails where it holds.

Any other pipe in the condition narrows by its last stage, read on the earlier stages' result; an iteration in the
earlier stages binds the element the last stage tests, which is refined inside the condition and nowhere after it
(:meth:`Narrowing.scoped`). A refinement allows only the categories the tested value may have, so a branch whose
refinement allows none of them for some name is a branch no run takes (:meth:`Narrowing.unreachable`). Inside a
refined part of the program every value refined under a name is restricted: an alternative keeps its category when
the refinement allows it, an unknown one takes the single allowed category, and any other is dropped.

An ``if`` stage of a pipe one of whose branches gives no output on any run (``empty``, ``error``) yields only where
one of its other branches is taken, so the stages after it are read where one of those branches' refinements holds,
the stage's input and the elements bound inside it excepted (:meth:`Narrowing.past`).
"""

from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Final, Literal, NamedTuple

from tai42_kit.utils.data.jq_reads.functions import Binding, Scope, readable
from tai42_kit.utils.data.jq_reads.outputs import yields, yields_truthy
from tai42_kit.utils.data.jq_reads.paths import ElementStep
from tai42_kit.utils.data.jq_reads.syntax_node import BINDING_STAGES, SyntaxNode
from tai42_kit.utils.data.jq_reads.values import (
    CONCRETE_CATEGORIES,
    TRUTHY_CATEGORIES,
    Alt,
    Read,
    Value,
    equality,
    truth,
)

__all__ = [
    "EQUALITY_OPERATORS",
    "EVERYWHERE",
    "INPUT",
    "JUNCTION_OPERATORS",
    "NO_RUN",
    "Condition",
    "Narrowing",
    "Operand",
    "Refinement",
    "Tested",
    "TestedName",
    "computes_type",
    "is_not",
]

EQUALITY_OPERATORS: Final = frozenset({"==", "!="})
"""The jq operators that compare two values for equality."""
JUNCTION_OPERATORS: Final = frozenset({"and", "or"})
"""The jq operators that join two conditions; the right one runs only where the left one has not decided."""
INPUT: Final = "."
"""The name of the input a condition and the parts it guards run on."""
_NOT_NULL: Final = CONCRETE_CATEGORIES - {"null"}
_FALSY: Final = frozenset({"null", "boolean"})

Name = Read | Binding
"""A name a refinement restricts a value under, other than the input: the read that reached it, or its binding."""
TestedName = Binding | Literal["."] | None
"""The name a tested value has where the test is: its variable's binding, the input (:data:`INPUT`), or none."""


@dataclass(frozen=True)
class Refinement:
    """What holds in a part of the program: the categories each refined name may have, and whether a run reaches it."""

    allowed: Mapping[Name, frozenset[str]] = field(default_factory=dict)
    """The categories each refined read or binding may have."""
    runs: bool = True
    """Whether a run may reach the part; ``False`` for a part a decided condition rules out."""
    input: frozenset[str] | None = None
    """The categories the input of the part may have, or ``None`` where the input is not refined."""


EVERYWHERE: Final = Refinement()
"""The refinement that tells nothing."""
NO_RUN: Final = Refinement(runs=False)
"""The refinement of a part of the program no run reaches. It restricts no value read there."""


class Condition(NamedTuple):
    """A condition's value, and what it refines where it holds and where it fails."""

    value: Value
    holds: Refinement
    fails: Refinement


class Tested(NamedTuple):
    """A tested value, and the name it has where the test is: its variable's binding, the input, or none."""

    value: Value
    name: TestedName = None


class Operand(NamedTuple):
    """An operand of a comparison: the value it tests, and the value whose jq ``type`` it computes, if it does."""

    tested: Tested
    type_subject: Tested | None


class Narrowing:
    """The refinement in force where the evaluation is, and the refinements a condition gives."""

    def __init__(self) -> None:
        """Narrow nothing until a refinement is entered."""
        self._allowed: dict[Name, frozenset[str]] = {}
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

    def state(self, scopes: Iterable[Scope]) -> tuple[frozenset[tuple[Name, frozenset[str]]], bool]:
        """All an evaluation of code read in ``scopes`` reads of the narrowing.

        That is the refinement in force on what the code can read, and whether a run reaches. It can read every read
        refined, since any value it is given or reads may be one of them, and the variables refined whose bindings are
        readable in ``scopes`` (:func:`~tai42_kit.utils.data.jq_reads.functions.readable`). The bindings made so far
        are not part of it: an evaluation compares only the bindings it makes with each other, and every one it makes
        is later than all it is given. Nor is the refinement of the input: the evaluation is given its input refined.
        """
        variables = [name for name in self._allowed if isinstance(name, Binding)]
        read = readable(variables, scopes) if variables else frozenset()
        return (
            frozenset(item for item in self._allowed.items() if not isinstance(item[0], Binding) or item[0] in read),
            self.reaches,
        )

    @staticmethod
    def compose(first: Refinement, second: Refinement) -> Refinement:
        """Both refinements at once: a name refined by both may have only the categories both allow."""
        runs = first.runs and second.runs
        if first.input is None or second.input is None:
            given = second.input if first.input is None else first.input
        else:
            given = first.input & second.input
        if not second.allowed:
            return Refinement(first.allowed, runs, given)
        merged = dict(first.allowed)
        for name, allowed in second.allowed.items():
            merged[name] = merged[name] & allowed if name in merged else allowed
        return Refinement(merged, runs, given)

    @staticmethod
    def either(first: Refinement, second: Refinement) -> Refinement:
        """Where one of the two refinements holds: a name refined by both may have the categories either allows.

        A name only one of them refines may have any category there; a refinement no run reaches leaves the other.
        """
        if Narrowing.unreachable(first):
            return second
        if Narrowing.unreachable(second):
            return first
        given = None if first.input is None or second.input is None else first.input | second.input
        return Refinement(
            {name: first.allowed[name] | second.allowed[name] for name in first.allowed.keys() & second.allowed.keys()},
            input=given,
        )

    @contextmanager
    def within(self, refinement: Refinement) -> Iterator[None]:
        """Evaluate, inside the block, where ``refinement`` holds too.

        The refinement in force is changed in place, only for the names ``refinement`` refines, and given back on
        leaving: entering costs the size of ``refinement``, never the size of the refinement already in force. The
        refinement of the input restricts the input the block is given (:meth:`restricted_input`), and rules out every
        run where it allows no category.
        """
        enclosing = [(name, self._allowed.get(name)) for name in refinement.allowed]
        for name, allowed in refinement.allowed.items():
            previous = self._allowed.get(name)
            self._set(name, allowed if previous is None else previous & allowed)
        ruled_out = not refinement.runs or refinement.input == frozenset()
        if ruled_out:
            self._no_run += 1
        try:
            yield
        finally:
            if ruled_out:
                self._no_run -= 1
            for name, previous in reversed(enclosing):
                self._set(name, previous)

    def _set(self, name: Name, allowed: frozenset[str] | None) -> None:
        """Make ``allowed`` the categories ``name`` may have in force, or lift its refinement when ``None``."""
        current = self._allowed.get(name)
        if current is not None and not current:
            self._emptied -= 1
        if allowed is None:
            del self._allowed[name]
            return
        self._allowed[name] = allowed
        if not allowed:
            self._emptied += 1

    @property
    def reaches(self) -> bool:
        """Whether a run may reach where the evaluation is: no refinement in force rules it out."""
        return not self._no_run and not self._emptied

    @staticmethod
    def unreachable(refinement: Refinement) -> bool:
        """Whether no run reaches the part of the program ``refinement`` holds in: a name may have no category."""
        return (
            not refinement.runs
            or refinement.input == frozenset()
            or any(not allowed for allowed in refinement.allowed.values())
        )

    @property
    def active(self) -> bool:
        """Whether a refinement restricts values."""
        return bool(self._allowed)

    def refine(self, value: Value) -> Value:
        """``value`` restricted by the refinement in force on the reads that reached it."""
        refined = self._allowed
        if not refined or not any(alt.origin is not None and (alt.origin, alt.copy) in refined for alt in value):
            return value
        out: set[Alt] = set()
        for alt in value:
            read = alt.read
            allowed = refined.get(read) if read is not None else None
            kept = alt if allowed is None else _restricted_alt(alt, allowed)
            if kept is not None:
                out.add(kept)
        return frozenset(out)

    def variable(self, binding: Binding) -> Value:
        """The value ``binding`` holds, restricted by the refinement in force on it."""
        if not self._allowed:
            return binding.value
        allowed = self._allowed.get(binding)
        return binding.value if allowed is None else _restricted(binding.value, allowed)

    @staticmethod
    def restricted_input(value: Value, refinement: Refinement) -> Value:
        """The input ``value`` as the part ``refinement`` holds in is given it."""
        return value if refinement.input is None else _restricted(value, refinement.input)

    @staticmethod
    def truthiness(tested: Tested, bound: int) -> tuple[Refinement, Refinement]:
        """What ``tested`` as a condition refines: not ``null`` where it holds, ``null`` or a boolean where it fails.

        A value jq takes as true on every run never fails, one it takes as false on every run never holds. ``bound``
        is :attr:`bound` taken before the test started.
        """
        truths = {truth(alt) for alt in tested.value}
        if truths <= {True}:
            return EVERYWHERE, NO_RUN
        if truths == {False}:
            return NO_RUN, EVERYWHERE
        return _refinement(tested, _NOT_NULL, bound), _refinement(tested, _FALSY, bound)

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
            return cls.compose(left.holds, right.holds), cls.either(left.fails, cls.compose(left.holds, right.fails))
        return cls.either(left.holds, cls.compose(left.fails, right.holds)), cls.compose(left.fails, right.fails)

    @staticmethod
    def comparison(op: str, operands: Sequence[Operand], bound: int) -> tuple[Refinement, Refinement]:
        """What the comparison ``op`` of the two ``operands`` refines where it holds and where it fails.

        ``bound`` is :attr:`bound` taken before the test started.
        """
        if op not in EQUALITY_OPERATORS:
            return EVERYWHERE, EVERYWHERE
        left, right = operands
        decided = equality(left.tested.value, right.tested.value)
        if decided is not None:
            return (EVERYWHERE, NO_RUN) if decided == (op == "==") else (NO_RUN, EVERYWHERE)
        for tested, other in ((left, right), (right, left)):
            if tested.type_subject is not None:
                category = _known_string(other.tested.value)
                if category is None:
                    continue
                subject, allowed = tested.type_subject, frozenset({category}) & CONCRETE_CATEGORIES
            elif other.tested.value and all(alt.category == "null" for alt in other.tested.value):
                subject, allowed = tested.tested, frozenset({"null"})
            else:
                continue
            equal = _refinement(subject, allowed, bound)
            unequal = _refinement(subject, CONCRETE_CATEGORIES - allowed, bound)
            return (equal, unequal) if op == "==" else (unequal, equal)
        return EVERYWHERE, EVERYWHERE

    @staticmethod
    def membership(source: Value, members: Value, *, both_yield: bool) -> tuple[Refinement, Refinement]:
        """What a test whether an output of ``source`` equals an output of ``members`` refines where it holds and fails.

        It never holds where no output of one can equal an output of the other
        (:func:`~tai42_kit.utils.data.jq_reads.values.equality`), and never fails where every pair is equal and both
        give an output on every run (``both_yield``); it refines no value.
        """
        decided = equality(source, members)
        if decided is False:
            return NO_RUN, EVERYWHERE
        if decided and both_yield:
            return EVERYWHERE, NO_RUN
        return EVERYWHERE, EVERYWHERE

    @staticmethod
    def scoped(condition: Condition, bound: int) -> Condition:
        """``condition``, read on a pipe stage's result, as it is seen where that stage started.

        A read of an element bound after ``bound``, inside the condition, is refined nowhere outside it, and neither
        is the stage's result, the input the condition was read on.
        """
        return Condition(condition.value, _outside(condition.holds, bound), _outside(condition.fails, bound))

    @staticmethod
    def past(yielding: Refinement, bound: int) -> Refinement:
        """What holds in the stages of a pipe after a stage that yields only where ``yielding`` holds.

        Those stages run on the stage's outputs, not on its input, and an element bound after ``bound``, where the
        stage started, is one inside the stage only: neither is refined past it.
        """
        return _outside(yielding, bound)

    @staticmethod
    def falsy(node: SyntaxNode, tested: Tested, *, bound: int) -> Refinement:
        """What it refines that ``node``, whose value is ``tested``, yields no output but ``null`` or ``false``.

        That is where the right side of ``//`` runs. No run reaches it when ``node`` always yields an output jq takes
        as true (:func:`yields_truthy`), or always yields one and every category of its value is one jq takes as
        true. Where ``node`` may yield no output its value may be anything. Otherwise only a value that is one value
        where the test starts yields exactly one output, so only its names are refined; ``bound`` is :attr:`bound`
        taken before the value was evaluated.
        """
        if yields_truthy(node):
            return NO_RUN
        if not yields(node):
            return EVERYWHERE
        value = tested.value
        if value and all(alt.category in TRUTHY_CATEGORIES for alt in value):
            return NO_RUN
        return _refinement(tested, _FALSY, bound)


def _refinement(tested: Tested, categories: frozenset[str], bound: int) -> Refinement:
    """Where ``tested`` may have only ``categories``: each of its names refined to those of them it may have."""
    allowed = _possible(tested.value, categories)
    names: dict[Name, frozenset[str]] = {}
    read = _tested_read(tested.value, bound)
    if read is not None:
        names[read] = allowed
    if isinstance(tested.name, Binding):
        names[tested.name] = allowed
    return Refinement(names, input=allowed if tested.name == INPUT else None)


def _outside(refinement: Refinement, bound: int) -> Refinement:
    """``refinement`` without the input and the reads of an element bound after ``bound``."""
    kept = {
        name: allowed
        for name, allowed in refinement.allowed.items()
        if isinstance(name, Binding) or _bound_by(name, bound)
    }
    if len(kept) == len(refinement.allowed) and refinement.input is None:
        return refinement
    return Refinement(kept, refinement.runs and refinement.input != frozenset())


def _restricted(value: Value, allowed: frozenset[str]) -> Value:
    """``value`` where it may have only the categories ``allowed``."""
    out: set[Alt] = set()
    for alt in value:
        kept = _restricted_alt(alt, allowed)
        if kept is not None:
            out.add(kept)
    return frozenset(out)


def _restricted_alt(alt: Alt, allowed: frozenset[str]) -> Alt | None:
    """``alt`` where it may have only the categories ``allowed``: itself when it may, else ``None``.

    An unknown one takes the single allowed category, or stays unknown.
    """
    if alt.category in allowed:
        return alt
    if alt.category != "any":
        return None
    return alt._replace(category=next(iter(allowed))) if len(allowed) == 1 else alt


def _known_string(value: Value) -> str | None:
    """The string ``value`` is on every run, or ``None`` when it is not one known string."""
    if len(value) != 1:
        return None
    (alt,) = value
    return alt.constant if alt.category == "string" and isinstance(alt.constant, str) else None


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
