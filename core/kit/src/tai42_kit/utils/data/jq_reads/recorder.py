"""The read set of one jq program: the paths it reads of its ``.``, or of each field its caller names, and variable.

The evaluator (:mod:`~tai42_kit.utils.data.jq_reads.evaluator`) tells this recorder each variable it evaluates
(:meth:`ReadRecorder.record_variable`), each literal key step that reads (:meth:`ReadRecorder.record_key`), each
read beyond literal key steps (:meth:`ReadRecorder.record_reach`, :meth:`ReadRecorder.record_element`) and each value
read whole (:meth:`ReadRecorder.consume`).

What is read of a source is a tree of literal keys. A key step opens the node of its key; a value used any other way
closes its node, which is then read whole, whatever is read below it. Telling a read again changes nothing, and
neither the iteration an element step is of nor the copy a read is off is part of what is recorded.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TypeGuard

from tai42_kit.utils.data.jq_reads.facts import ReadSet, SourceReads
from tai42_kit.utils.data.jq_reads.paths import ElementStep, PathSegment
from tai42_kit.utils.data.jq_reads.values import Alt, Origin, Value

__all__ = ["ReadRecorder"]


@dataclass
class _Node:
    """What is read of one value: whole, or the entries by key."""

    children: dict[str, "_Node"] = field(default_factory=dict)
    whole: bool = False

    def close(self) -> None:
        self.whole = True
        self.children.clear()

    def reads(self) -> SourceReads:
        if self.whole:
            return SourceReads(frozenset(), whole=True)
        return SourceReads.of({key: child.reads() for key, child in self.children.items()})


def _is_variable(head: object) -> TypeGuard[str]:
    return isinstance(head, str) and head.startswith("$")


def _extends(origin: Origin, start: Origin) -> bool:
    """Whether ``origin`` is ``start`` or a value read below it."""
    return origin[: len(start)] == start


class ReadRecorder:
    """Records the reads of one program, by source and path."""

    def __init__(self, fields: Iterable[str] | None) -> None:
        """Record nothing yet: the sources are the ``fields`` of the ``.``, or the ``.`` itself for ``None``."""
        self._document = _Node() if fields is None else None
        self._fields = {name: _Node() for name in fields or ()}
        self._variables: dict[str, _Node] = {}

    def read_set(self) -> ReadSet:
        """The ``.``, field and variable reads recorded."""
        return ReadSet(
            document=self._document.reads() if self._document is not None else None,
            fields={name: node.reads() for name, node in self._fields.items()},
            variables={root[1:]: node.reads() for root, node in self._variables.items()},
            fallback_reason=None,
        )

    def record_variable(self, root: str) -> None:
        """Record that the variable root ``root`` (``$name``) is evaluated; nothing of it is read yet."""
        self._variables.setdefault(root, _Node())

    def _source(self, origin: Origin) -> tuple[_Node, Origin] | None:
        """The source the value read at ``origin`` is of, and the path below it; ``None`` when it is of none."""
        if origin and _is_variable(origin[0]):
            return self._variables.setdefault(origin[0], _Node()), origin[1:]
        if self._document is not None:
            return self._document, origin
        node = self._fields.get(origin[0]) if origin and isinstance(origin[0], str) else None
        return None if node is None else (node, origin[1:])

    def _node(self, origin: Origin) -> _Node | None:
        """The node of the value read at ``origin``; ``None`` when it is of no source or in a value read whole.

        An element step reads which elements the value it steps into holds, so it closes that value's node.
        """
        source = self._source(origin)
        if source is None:
            return None
        node, below = source
        for step in below:
            if node.whole:
                return None
            if isinstance(step, ElementStep):
                node.close()
                return None
            node = node.children.setdefault(step, _Node())
        return None if node.whole else node

    def _close(self, origin: Origin) -> None:
        """The value read at ``origin`` is read whole; the ``.`` read whole reads every field whole."""
        if not origin and self._document is None:
            for node in self._fields.values():
                node.close()
            return
        node = self._node(origin)
        if node is not None:
            node.close()

    def consume(self, value: Value) -> None:
        """Every value read that ``value`` may be is read whole."""
        for alt in value:
            if alt.origin is not None:
                self._close(alt.origin)

    def record_path_target(self, value: Value, path_input: Value) -> None:
        """Record ``value`` as a path expression's target over the input ``path_input``.

        jq rejects a path that does not start at the expression's input, assigning nothing, with an error that prints
        the value reached: a variable an alternative of ``value`` is read from, beyond what ``path_input`` is read
        from, is read whole.
        """
        for alt in value:
            if not alt.origin or not _is_variable(alt.origin[0]):
                continue
            if not any(_extends(alt.origin, start.origin) for start in path_input if start.origin):
                self._close(alt.origin[:1])

    def record_reach(self, origin: Origin | None, *steps: PathSegment) -> None:
        """Record a read beyond literal key steps of the value at ``origin``, then ``steps``."""
        if origin is not None:
            self._close((*origin, *steps))

    def record_element(self, origin: Origin | None) -> None:
        """Record an index or an iteration of the value at ``origin``.

        It reads which entries the value holds (how many elements it yields, which one an index gives): it whole.
        """
        if origin is not None:
            self._close(origin)

    def is_whole_source(self, alt: Alt) -> bool:
        """``alt`` is the ``.`` or a source itself: a value a rewritten copy carries on."""
        if alt.origin is None:
            return False
        if not alt.origin:
            return True
        if len(alt.origin) != 1:
            return False
        head = alt.origin[0]
        return _is_variable(head) or head in self._fields

    def record_key(self, origin: Origin, key: str) -> None:
        """Record the read of ``key`` off the value read at ``origin``, whatever that value's categories."""
        self._node((*origin, key))
