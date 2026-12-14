"""The value domain of the jq type analysis: a value is a set of alternatives, each a category and a read path.

An alternative of a scalar the program spells as a literal also holds that scalar (:attr:`Alt.constant`), so a
comparison of known values (:func:`equality`) and a known value as a condition (:func:`truth`) are decided.
"""

from decimal import Decimal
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
    "alternatives",
    "computed",
    "equality",
    "number_equality",
    "truth",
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
    constant: str | Decimal | bool | None = None
    """The ``boolean``, ``number`` (the exact value of its literal) or ``string`` the alternative is, when the program
    spells it as a literal; ``None`` when it is not known. A ``null`` is known by its category."""

    @property
    def read(self) -> Read | None:
        """The read that reached the value, its read path and the data it is off; ``None`` for a computed value."""
        return None if self.origin is None else (self.origin, self.copy)


Value = frozenset[Alt]
"""The alternatives a jq expression may produce; the empty set is a value no run produces."""


def alternatives(categories: frozenset[str], origin: Origin | None, copy: int = 0) -> Value:
    """The value of the ``categories``, each reached by the read path ``origin`` off the data ``copy``."""
    return frozenset([Alt(category, origin, copy) for category in categories])


def computed(category: str) -> Value:
    """A computed value of ``category`` nothing more is known of."""
    return frozenset({Alt(category, None)})


def equality(left: Value, right: Value) -> bool | None:
    """Whether ``left == right`` on every run (``True``), on no run (``False``), or ``None`` when that is not known.

    Each pair of an alternative of ``left`` and one of ``right`` is decided: values of two categories are never equal,
    two ``null`` are, and two known scalars are when jq's ``==`` says so (two numbers as :func:`number_equality`).
    ``None`` when a pair is not decided, the pairs disagree, or a side has no alternative.
    """
    decided = {_equal(first, second) for first in left for second in right}
    return decided.pop() if len(decided) == 1 else None


def _equal(left: Alt, right: Alt) -> bool | None:
    if "any" in (left.category, right.category):
        return None
    if left.category != right.category:
        return False
    if left.category == "null":
        return True
    if left.constant is None or right.constant is None:
        return None
    if isinstance(left.constant, Decimal) and isinstance(right.constant, Decimal):
        return number_equality(left.constant, right.constant)
    return left.constant == right.constant


def number_equality(left: Decimal, right: Decimal) -> bool | None:
    """Whether jq's ``left == right`` holds, or ``None`` when jq builds differ on it.

    A jq build compares two numbers either at their literals' full precision or as IEEE doubles, so a pair is
    decided only when both comparisons agree.
    """
    exact = left == right
    return exact if exact == (float(left) == float(right)) else None


def truth(alt: Alt) -> bool | None:
    """Whether jq takes ``alt`` as true, or ``None`` when that is not known: all but ``null`` and ``false`` are."""
    if alt.category in TRUTHY_CATEGORIES:
        return True
    if alt.category == "null":
        return False
    return alt.constant if isinstance(alt.constant, bool) else None
