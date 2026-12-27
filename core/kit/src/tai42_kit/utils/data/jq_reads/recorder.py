"""The read set of one jq program under one typing: what it reads of its ``.``, of each declared field and variable.

The evaluator (:mod:`~tai42_kit.utils.data.jq_reads.evaluator`) tells this recorder each variable it evaluates
(:meth:`ReadRecorder.record_variable`), each literal key step that reads (:meth:`ReadRecorder.record_key`), each
read beyond literal key steps (:meth:`ReadRecorder.record_reach`) and each value read whole
(:meth:`ReadRecorder.consume`); the recorder passes every one of them on to its listener.

Every source is one accumulator of keys and a whole flag, by a source id: ``()`` for the ``.`` of a typing that
declares it a source, the field name for a declared field, ``$name`` for a variable.
"""

from collections.abc import Mapping
from typing import TypeGuard

from tai42_kit.utils.data.jq_reads.facts import ReadSet, SourceReads
from tai42_kit.utils.data.jq_reads.listener import ReadListener
from tai42_kit.utils.data.jq_reads.paths import ElementStep, PathSegment
from tai42_kit.utils.data.jq_reads.typing import Typing
from tai42_kit.utils.data.jq_reads.values import Alt, Origin, Value

__all__ = ["ReadRecorder"]

_Source = str | tuple[()]

_DOCUMENT: tuple[()] = ()


def _is_variable(head: object) -> TypeGuard[str]:
    return isinstance(head, str) and head.startswith("$")


def _extends(origin: Origin, start: Origin) -> bool:
    """Whether ``origin`` is ``start`` or a value read below it."""
    return origin[: len(start)] == start


class ReadRecorder:
    """Records the reads of one program: the keys of each source, and which sources are read whole."""

    def __init__(self, typing: Typing, listener: ReadListener) -> None:
        """Record nothing yet, of ``typing``'s sources; tell ``listener`` of every read."""
        self._typing = typing
        self._listener = listener
        self._fields = tuple(name for name, declared in typing.fields.items() if declared.source)
        sources: tuple[_Source, ...] = (*((_DOCUMENT,) if typing.document else ()), *self._fields)
        self.keys: dict[_Source, set[str]] = {source: set() for source in sources}
        self.whole: dict[_Source, bool] = dict.fromkeys(sources, False)

    def read_set(self) -> ReadSet:
        """The ``.``, field and variable reads recorded."""
        return ReadSet(
            document=self._reads(_DOCUMENT) if self._typing.document else None,
            fields={name: self._reads(name) for name in self._fields},
            variables={source[1:]: self._reads(source) for source in self.keys if _is_variable(source)},
            fallback_reason=None,
        )

    def _reads(self, source: _Source) -> SourceReads:
        return SourceReads(frozenset(self.keys[source]), self.whole[source])

    def record_variable(self, root: str) -> None:
        """Record that the variable root ``root`` (``$name``) is evaluated; it is read for no key yet."""
        self.keys.setdefault(root, set())
        self.whole.setdefault(root, False)

    def record_variable_reads(self, reads: Mapping[str, PathSegment]) -> None:
        """Record a modelled call's reads of variable entries: a key, or the whole variable for an element step."""
        for name, entry in reads.items():
            root = f"${name}"
            if isinstance(entry, str):
                self._add_key(root, entry)
            else:
                self._read_whole(root)

    def _add_key(self, source: _Source, key: str) -> None:
        self.keys.setdefault(source, set()).add(key)
        self.whole.setdefault(source, False)

    def _read_whole(self, source: _Source) -> None:
        self.keys.setdefault(source, set())
        self.whole[source] = True

    def _source(self, origin: Origin | None) -> _Source | None:
        """The source the value read at ``origin`` is, when it is one."""
        if origin == () and self._typing.document:
            return _DOCUMENT
        if origin is None or len(origin) != 1:
            return None
        head = origin[0]
        if _is_variable(head):
            return head
        if isinstance(head, str) and head in self._fields:
            return head
        return None

    def _followed(self, source: _Source) -> bool:
        if source == _DOCUMENT:
            return False
        name = str(source)
        declared = self._typing.variables.get(name[1:]) if _is_variable(name) else self._typing.fields.get(name)
        return declared is not None and declared.followed

    def consume(self, value: Value) -> None:
        """The ``.``, a field or a variable in ``value`` is read whole; the ``.`` reads every declared field whole."""
        for alt in value:
            self.record_reach(alt.origin)
            if alt.origin == ():
                for name in self._fields:
                    self.whole[name] = True
            source = self._source(alt.origin)
            if source is not None:
                self._read_whole(source)

    def record_path_target(self, value: Value, path_input: Value) -> None:
        """Record ``value`` as a path expression's target over the input ``path_input``.

        jq rejects a path that does not start at the expression's input, assigning nothing, with an error that prints
        the value reached: a variable an alternative of ``value`` is read from, beyond what ``path_input`` is read
        from, is read whole, and the path's steps on it are reads as any read's are: the key step that ends it is a
        key read off its holder and the target is reached whole.
        """
        for alt in value:
            if not alt.origin or not _is_variable(alt.origin[0]):
                continue
            if not any(_extends(alt.origin, start.origin) for start in path_input if start.origin):
                self._read_whole(str(alt.origin[0]))
                *holder, last = alt.origin
                if holder and isinstance(last, str):
                    self.record_key(tuple(holder), last)
                self.record_reach(alt.origin)

    def record_reach(self, origin: Origin | None, *steps: PathSegment) -> None:
        """Record a read beyond literal key steps of the value at ``origin``, then ``steps``.

        A source read with no literal key below it (the source itself, or an element step first) is read whole.
        """
        if not origin:
            return
        self._listener.reach(origin, steps)
        source = self._source(origin[:1])
        below = (*origin[1:], *steps)
        if source is not None and (not below or isinstance(below[0], ElementStep)):
            self._read_whole(source)

    def record_element(self, origin: Origin | None) -> None:
        """Record an index or an iteration of the value at ``origin``.

        Of a source it reads which entries it holds (how many elements it yields, which one an index gives): that
        source whole.
        """
        source = self._source(origin)
        if source is not None:
            self._read_whole(source)

    def is_whole_source(self, alt: Alt) -> bool:
        """``alt`` is the ``.`` or a source not followed: a value a rewritten copy carries on."""
        if alt.origin == ():
            return True
        source = self._source(alt.origin)
        return source is not None and not self._followed(source)

    def record_key(self, origin: Origin, key: str) -> None:
        """Record the read of ``key`` off the value read at ``origin``, whatever that value's categories."""
        self._listener.key(origin, key)
        source = self._source(origin)
        if source is not None:
            self._add_key(source, key)
