"""The read paths the jq read analysis follows.

A path is the sequence of steps a program takes below a value it reads: an object key, or an
:class:`ElementStep` into one element of an array (an index or an iteration). An iteration step may name its
binding, which tells one evaluation of the iteration from another.
"""

from dataclasses import dataclass

__all__ = ["ElementStep", "PathSegment"]


@dataclass(frozen=True)
class ElementStep:
    """An index or iterate step of a read path: one element of the value it steps into."""

    index: str = ""
    """The number index as written (``0``, ``-1``), or ``""`` for an iteration or a computed index."""
    binding: int = 0
    """For an iteration, which evaluation of it reached the element, ``0`` when none is told apart. Each evaluation of
    an iteration binds its elements anew: the element one evaluation is on is one value, and another evaluation of the
    same path is a read of every element again."""


PathSegment = str | ElementStep
"""One step of a read path: an object key, or an :class:`ElementStep`."""
