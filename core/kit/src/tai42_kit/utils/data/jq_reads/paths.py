"""The read paths the jq read analysis records, and how a read is echoed in a message.

A path is the sequence of steps a program takes below a value it reads: an object key, or an
:class:`ElementStep` into one element of an array (an index or an iteration). An iteration step may name its
binding, which tells one evaluation of the iteration from another; a reported path carries none (:func:`read_path`).
"""

import json
import re
from dataclasses import dataclass
from typing import Final

__all__ = ["ElementStep", "PathSegment", "dotted_path", "origin_text", "path_text", "read_path"]

_IDENTIFIER_RE: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class ElementStep:
    """An index or iterate step of a read path: one element of the value it steps into."""

    index: str = ""
    """The number index as written (``0``, ``-1``), a slice's bounds as written (``1:``, ``:3``, ``1:3``), or ``""``
    for an iteration or a computed index."""
    binding: int = 0
    """For an iteration, which evaluation of it reached the element, ``0`` when none is told apart. Each evaluation of
    an iteration binds its elements anew: the element one evaluation is on is one value, and another evaluation of the
    same path is a read of every element again."""


PathSegment = str | ElementStep
"""One step of a read path: an object key, or an :class:`ElementStep`."""


def read_path(path: tuple[PathSegment, ...]) -> tuple[PathSegment, ...]:
    """``path`` as it is reported: every step without its binding."""
    return tuple(ElementStep(step.index) if isinstance(step, ElementStep) and step.binding else step for step in path)


def path_text(*segments: PathSegment) -> str:
    """The jq text of the path ``segments``: an identifier key as ``.key``, any other key as ``["key"]``.

    An element step renders as ``[<index>]`` (``[]`` for an iteration or a computed index).
    """
    parts: list[str] = []
    for segment in segments:
        if isinstance(segment, ElementStep):
            parts.append(f"[{segment.index}]")
        elif _IDENTIFIER_RE.fullmatch(segment):
            parts.append(f".{segment}")
        else:
            parts.append(f"[{json.dumps(segment)}]")
    return "".join(parts)


def dotted_path(root: str, *segments: PathSegment) -> str:
    """The jq text of the read of ``segments`` off ``root``: a variable root (``$x``) as is, else ``.root``."""
    return (root if root.startswith("$") else f".{root}") + path_text(*segments)


def origin_text(origin: tuple[PathSegment, ...] | None) -> str | None:
    """The jq text of the read path ``origin`` from the program's input (``.`` for the input itself).

    ``None`` when there is no read path (a computed value).
    """
    if origin is None:
        return None
    if not origin:
        return "."
    head = origin[0]
    return dotted_path(head, *origin[1:]) if isinstance(head, str) else None
