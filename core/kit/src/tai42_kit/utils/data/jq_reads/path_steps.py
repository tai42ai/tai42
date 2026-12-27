"""A jq path step on an abstract value: the value each step yields, and the alternatives jq raises on.

A key step, an index or an iteration yields a value of unknown category at the path it reads; ``null`` steps to
``null``. Each step records the read it makes with the read recorder (the key step a plain assignment writes makes
none). An alternative jq raises on (a key step on an array or a scalar other than ``null``, a number index on an
object or such a scalar, a slice of an object, a number or a boolean, an iteration of ``null`` or a scalar) yields
nothing, so nothing downstream is read through it.
"""

from collections.abc import Callable
from typing import Final

from tai42_kit.utils.data.jq_reads.paths import ElementStep, PathSegment
from tai42_kit.utils.data.jq_reads.recorder import ReadRecorder
from tai42_kit.utils.data.jq_reads.values import ANY, Alt, Origin, Value, alternatives, computed

__all__ = ["PathSteps"]

_KEY_FAILS: Final = frozenset({"array", "string", "number", "boolean"})
_NOTHING: Final[Value] = frozenset()


class PathSteps:
    """The path steps of one analysis, read through its recorder."""

    def __init__(self, reads: ReadRecorder) -> None:
        """Record the reads of the steps in ``reads``."""
        self._reads = reads

    def key(self, value: Value, key: str) -> Value:
        """``value.key``."""
        return _each(value, lambda alt: self._key_alt(alt, key, read=True))

    def written_key(self, value: Value, key: str) -> Value:
        """``value.key`` as the step a plain assignment writes: as :meth:`key`, recording no read."""
        return _each(value, lambda alt: self._key_alt(alt, key, read=False))

    def element(self, value: Value, step: ElementStep, *, iterate: bool) -> Value:
        """The element ``step`` of ``value``: one number index, or every element when ``iterate``."""
        return _each(value, lambda alt: self._element_alt(alt, step, iterate=iterate))

    def elements(self, value: Value, step: ElementStep) -> Value:
        """Several number indexes (``.a[0, 1]``): each raises where one would; their elements are several values."""
        found = self.element(value, step, iterate=False)
        self._reads.consume(found)
        return computed("any") if found else _NOTHING

    def slice(self, value: Value) -> Value:
        """A slice of ``value``."""
        return _each(value, self._slice_alt)

    def _key_alt(self, alt: Alt, key: str, *, read: bool) -> Value:
        if read and alt.origin is not None:
            self._reads.record_key(alt.origin, key)
        if alt.category in _KEY_FAILS:
            return _NOTHING
        child = _extend(alt.origin, key)
        if alt.category == "object":
            return alternatives(ANY, child, alt.copy)
        return frozenset({alt._replace(origin=child)})

    def _element_alt(self, alt: Alt, step: ElementStep, *, iterate: bool) -> Value:
        if self._reads.is_whole_source(alt):
            # The ``.`` and a source are read whole by an index or an iteration.
            self._reads.consume(frozenset({alt}))
            return _NOTHING if alt.category == "object" and not iterate else computed("any")
        self._reads.record_element(alt.origin)
        child = _extend(alt.origin, step)
        if alt.category in ("array", "any") or (alt.category == "object" and iterate):
            return alternatives(ANY, child, alt.copy)
        if alt.category == "null" and not iterate:
            return alternatives(frozenset({"null"}), child, alt.copy)
        return _NOTHING

    def _slice_alt(self, alt: Alt) -> Value:
        self._reads.record_element(alt.origin)
        return computed(alt.category) if alt.category in ("array", "string", "null", "any") else _NOTHING


def _each(value: Value, taken: Callable[[Alt], Value]) -> Value:
    """What a step yields on each alternative of ``value``: ``taken`` gives nothing for one jq raises on."""
    return frozenset().union(*map(taken, value))


def _extend(origin: Origin | None, step: PathSegment) -> Origin | None:
    return None if origin is None else (*origin, step)
