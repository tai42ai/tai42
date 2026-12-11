"""The value domain of the jq type analysis: a value is a set of alternatives, each a category and a read path."""

from typing import Final, NamedTuple

from tai42_kit.utils.data.jq_reads.paths import PathSegment

__all__ = [
    "ANY",
    "BUILTIN_OUTPUTS",
    "CONCRETE_CATEGORIES",
    "TRUTHY_CATEGORIES",
    "Alt",
    "Origin",
    "Read",
    "Value",
]

CONCRETE_CATEGORIES: Final[frozenset[str]] = frozenset({"null", "boolean", "number", "string", "array", "object"})
"""The six jq value categories."""
ANY: Final[frozenset[str]] = frozenset({"any"})
"""A value nothing is known about."""
TRUTHY_CATEGORIES: Final[frozenset[str]] = frozenset({"number", "string", "array", "object"})
"""The categories whose every value jq takes as true: all but ``null`` and ``boolean``."""
BUILTIN_OUTPUTS: Final[dict[str, str]] = {"type": "string", "not": "boolean", "length": "number"}
"""The builtins of no argument known here: each yields exactly one output, of this category, or raises."""

Origin = tuple[PathSegment, ...]
"""A read path from the program's input: ``()`` is the input ``.``, ``("a", "b")`` its ``.a.b``, and ``("$x", "k")``
the ``$x.k`` variable read. Each iteration step in it names its binding, so the elements of two evaluations of one
iteration are two reads."""

Read = tuple[Origin, int]
"""Which read reached a value: its read path, and the data it read that path off (:attr:`Alt.copy`)."""


class Alt(NamedTuple):
    """One alternative of a value: what jq value category it is, and which read reached it."""

    category: str
    """``null``, ``boolean``, ``number``, ``string``, ``array``, ``object``, or ``any`` when nothing is known."""
    origin: Origin | None
    """The read path that reached the value, or ``None`` for a computed value."""
    copy: int = 0
    """The data the read path is off: ``0`` for the program's own input, else the number of the assignment whose
    rewritten copy it reads. A read off a copy is another read than the same path off the input."""

    @property
    def read(self) -> Read | None:
        """The read that reached the value, its read path and the data it is off; ``None`` for a computed value."""
        return None if self.origin is None else (self.origin, self.copy)


Value = frozenset[Alt]
"""The alternatives a jq expression may produce; the empty set is a value no run produces."""
