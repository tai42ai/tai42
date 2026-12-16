"""jq's destructuring patterns, and the plain bindings a pattern stands for.

``E as [$a, {k: $b}] | B`` binds ``$a`` and ``$b`` to parts of the value of ``E``; it is the same program as binding
that value to a fresh name and each part to a name of its own, one ``as`` stage at a time, then each pattern
variable to its part. The evaluator reads those ``as`` stages exactly, so a pattern needs no evaluation of its own.

The stages follow jq's order of matching: an array pattern matches its elements last first, an object pattern its
entries in order, and ``$name: pattern`` binds ``$name`` before it matches ``pattern``. A variable a pattern binds
twice holds the part matched first. A key expression (``(E): pattern``, an interpolated string key) runs on the part
it indexes and sees only the variables bound outside the pattern, so the pattern variables are bound after every
part is matched.
"""

from collections.abc import Callable
from dataclasses import dataclass

from tai42_kit.utils.data.jq_reads.syntax_node import SyntaxNode

__all__ = ["ArrayPattern", "ObjectPattern", "Pattern", "PatternEntry", "VariablePattern", "destructure"]


@dataclass(frozen=True)
class VariablePattern:
    """``$name``: the whole value, bound to ``name``."""

    name: str


@dataclass(frozen=True)
class ArrayPattern:
    """``[p0, p1, …]``: element ``i`` matched by pattern ``i``."""

    elements: tuple["Pattern", ...]


@dataclass(frozen=True)
class PatternEntry:
    """One entry of an object pattern: the key it indexes, the variable it binds, the pattern it matches.

    ``$name`` binds ``name`` to the entry at ``"name"``; ``$name: p`` binds it and matches ``p``; ``key: p`` matches
    ``p`` only.
    """

    key: str | SyntaxNode
    """A constant key, or the expression that computes the key from the value the entry indexes."""
    variable: str | None
    pattern: "Pattern | None"


@dataclass(frozen=True)
class ObjectPattern:
    """``{entry, …}``: each entry matched in order."""

    entries: tuple[PatternEntry, ...]


Pattern = VariablePattern | ArrayPattern | ObjectPattern


def destructure(pattern: Pattern, fresh: Callable[[], str]) -> tuple[str, tuple[SyntaxNode, ...]]:
    """The name the matched value is bound to, and the ``as`` stages that bind ``pattern``'s variables from it.

    ``fresh`` gives a variable name no program can write, a new one at each call. A bare ``$name`` is bound as it
    is, with no stage.
    """
    if isinstance(pattern, VariablePattern):
        return pattern.name, ()
    whole = fresh()
    lowering = _Lowering(fresh)
    lowering.match(pattern, whole)
    return whole, lowering.stages()


class _Lowering:
    """The ``as`` stages that match a pattern part by part, and where each pattern variable is matched first."""

    def __init__(self, fresh: Callable[[], str]) -> None:
        self._fresh = fresh
        self._parts: list[SyntaxNode] = []
        self._variables: dict[str, str] = {}

    def match(self, pattern: Pattern, holder: str) -> None:
        """Match ``pattern`` against the value bound to ``holder``."""
        if isinstance(pattern, VariablePattern):
            self._variables.setdefault(pattern.name, holder)
        elif isinstance(pattern, ArrayPattern):
            for index in reversed(range(len(pattern.elements))):
                part = self._part(SyntaxNode("number_index", (_variable(holder),), name=str(index)))
                self.match(pattern.elements[index], part)
        else:
            for entry in pattern.entries:
                part = self._part(_entry(holder, entry.key))
                if entry.variable is not None:
                    self._variables.setdefault(entry.variable, part)
                if entry.pattern is not None:
                    self.match(entry.pattern, part)

    def stages(self) -> tuple[SyntaxNode, ...]:
        """Every part's binding, then each pattern variable's."""
        bound = (SyntaxNode("as", (_variable(part),), name=name) for name, part in self._variables.items())
        return (*self._parts, *bound)

    def _part(self, source: SyntaxNode) -> str:
        name = self._fresh()
        self._parts.append(SyntaxNode("as", (source,), name=name))
        return name


def _entry(holder: str, key: str | SyntaxNode) -> SyntaxNode:
    """The entry of the value bound to ``holder`` at ``key``, a computed key run on that value."""
    if isinstance(key, str):
        return SyntaxNode("key", (_variable(holder),), name=key)
    return SyntaxNode("dynamic_index", (_variable(holder), SyntaxNode("pipe", (_variable(holder), key))))


def _variable(name: str) -> SyntaxNode:
    return SyntaxNode("var", name=name)
