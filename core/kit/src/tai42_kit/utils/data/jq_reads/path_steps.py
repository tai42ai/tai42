"""The typing of a jq path step on an abstract value: the value each step yields, and where jq raises on it.

A key step on a declared field, on a known entry of a field or a variable, or deeper takes its categories from the
typing; an index or an iteration of an array read takes its element's. Each step records the read it makes with the
read recorder (the key step a plain assignment writes makes none), and each alternative jq raises on (the step kinds of
the evaluator's module docstring) is a failure (:class:`~tai42_kit.utils.data.jq_reads.facts.IndexFailure`) when no
other alternative of the same read survives it.
"""

from collections.abc import Callable
from typing import Final

from tai42_kit.utils.data.jq_reads.facts import IndexFailure
from tai42_kit.utils.data.jq_reads.memo import TracedReads
from tai42_kit.utils.data.jq_reads.paths import ElementStep, PathSegment, read_path
from tai42_kit.utils.data.jq_reads.typing import Typing
from tai42_kit.utils.data.jq_reads.values import ANY, Alt, Origin, Value, alternatives, computed

__all__ = ["PathSteps"]

_KEY_FAILS: Final = frozenset({"array", "string", "number", "boolean"})


class PathSteps:
    """The path steps of one analysis: typed by its typing, read through its recorder, failing into its findings."""

    def __init__(self, typing: Typing, reads: TracedReads, add_failure: Callable[[IndexFailure], None]) -> None:
        """Type steps by ``typing``, record their reads in ``reads`` and give each failure to ``add_failure``."""
        self._typing = typing
        self._reads = reads
        self._add_failure = add_failure

    def key(self, value: Value, key: str) -> Value:
        """``value.key``."""
        return self._taken(value, key, lambda alt: self._key_alt(alt, key))

    def written_key(self, value: Value, key: str) -> Value:
        """``value.key`` as the step a plain assignment writes: typed and failing as :meth:`key`, recording no read."""
        return self._taken(value, key, lambda alt: self._key_alt(alt, key, read=False))

    def element(self, value: Value, step: ElementStep, *, iterate: bool) -> Value:
        """The element ``step`` of ``value``: one number index, or every element when ``iterate``."""
        return self._taken(value, step, lambda alt: self._element_alt(alt, step, iterate=iterate))

    def elements(self, value: Value, step: ElementStep) -> Value:
        """Several number indexes (``.a[0, 1]``): each raises where one would; their elements are several values."""

        def typed(alt: Alt) -> Value | None:
            element = self._element_alt(alt, step, iterate=False)
            if element is None:
                return None
            self._reads.consume(element)
            return computed("any")

        return self._taken(value, step, typed)

    def slice(self, value: Value, step: ElementStep) -> Value:
        """The slice ``step`` of ``value``."""
        return self._taken(value, step, self._slice_alt)

    def _taken(self, value: Value, step: PathSegment, typed: Callable[[Alt], Value | None]) -> Value:
        """Apply ``step`` to each alternative of ``value``: ``typed`` gives its result, or ``None`` when jq raises.

        A failing alternative is dropped from the result. It is recorded as a failure when no alternative of the same
        read (the same origin) that is not ``null`` survives the step: the read then raises here whenever it holds a
        value, while a read whose other categories pass (an error that is a string or an object) proves nothing. A
        read's ``null`` failure is recorded after its other ones, so the first failure of a read names the type it
        holds when it holds a value.
        """
        if len(value) == 1:
            (alt,) = value
            result = typed(alt)
            if result is None:
                self._add_failure(_index_failure(alt, step))
                return frozenset()
            return result
        out: set[Alt] = set()
        failing: list[Alt] = []
        survivors: set[Origin | None] = set()
        for alt in value:
            result = typed(alt)
            if result is None:
                failing.append(alt)
                continue
            out |= result
            if alt.category != "null":
                survivors.add(alt.origin)
        failures = [_index_failure(alt, step) for alt in failing if alt.origin not in survivors]
        for failure in sorted(failures, key=lambda failure: (failure.category == "null", repr(failure))):
            self._add_failure(failure)
        return frozenset(out)

    def _key_alt(self, alt: Alt, key: str, *, read: bool = True) -> Value | None:
        if read and alt.origin is not None:
            self._reads.record_key(alt.origin, key)
        if alt.category in _KEY_FAILS:
            return None
        child = _extend(alt.origin, key)
        if alt.category != "object":
            return frozenset({alt._replace(origin=child)})
        if alt.copy:
            # A copy's fields are whatever the assignment left there, which the typing does not type.
            return alternatives(ANY, child, alt.copy)
        return self._object_field(alt.origin, key)

    def _object_field(self, origin: Origin | None, key: str) -> Value:
        """The field ``key`` of the object read at ``origin``, typed by the typing."""
        typing = self._typing
        if origin is None:
            return computed("any")
        child = (*origin, key)
        if origin == ():
            declared = typing.fields.get(key)
            if declared is not None:
                return alternatives(declared.categories, child)
            if typing.closed:
                return computed("null")
        elif len(origin) == 1 and isinstance(origin[0], str):
            head = origin[0]
            declared = typing.variables.get(head[1:]) if head.startswith("$") else typing.fields.get(head)
            if declared is not None and declared.entries is not None:
                return alternatives(declared.entries.get(key, declared.unknown), child)
        return alternatives(typing.field(child), child)

    def _element_alt(self, alt: Alt, step: ElementStep, *, iterate: bool) -> Value | None:
        if self._reads.is_whole_source(alt):
            # The ``.`` and a source not followed are read whole by an index or an iteration.
            self._reads.consume(frozenset({alt}))
            if alt.category == "object" and not iterate:
                return None
            return computed("any")
        self._reads.record_element(alt.origin)
        child = _extend(alt.origin, step)
        if alt.category == "array":
            if alt.origin is not None and not alt.copy:
                return alternatives(self._typing.element(alt.origin), child)
            return alternatives(ANY, child, alt.copy)
        if alt.category == "object":
            # An object's values are any value, reached by the same read as its other categories' elements.
            return alternatives(ANY, child, alt.copy) if iterate else None
        if alt.category == "null":
            # ``null[n]`` is null; iterating null raises.
            return None if iterate else alternatives(frozenset({"null"}), child, alt.copy)
        if alt.category == "any":
            return alternatives(ANY, child, alt.copy)
        return None

    def _slice_alt(self, alt: Alt) -> Value | None:
        if self._reads.is_whole_source(alt):
            self._reads.consume(frozenset({alt}))
        else:
            self._reads.record_element(alt.origin)
        if alt.category in ("array", "string", "null", "any"):
            return computed(alt.category)
        return None


def _extend(origin: Origin | None, step: PathSegment) -> Origin | None:
    return None if origin is None else (*origin, step)


def _index_failure(alt: Alt, step: PathSegment) -> IndexFailure:
    """The failure of ``step`` on ``alt``, its read path and its step reported without bindings."""
    origin = read_path(alt.origin) if alt.origin is not None else None
    (reported_step,) = read_path((step,))
    return IndexFailure(origin, reported_step, alt.category)
