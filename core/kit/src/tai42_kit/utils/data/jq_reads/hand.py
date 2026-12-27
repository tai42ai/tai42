"""What a jq program is handed: each source cut to the entries its read set says it reads.

The entries a program is not handed are ones it never reads (:mod:`~tai42_kit.utils.data.jq_reads.evaluator`,
soundness of the read set).
"""

from collections.abc import Callable, Mapping
from typing import Any

from tai42_kit.utils.data.jq_reads.facts import ReadSet, SourceReads

__all__ = ["handed_variables", "narrowed", "narrowed_first"]


def narrowed(value: Any, reads: SourceReads | None) -> Any:
    """Only what ``reads`` names of the object ``value``, at every depth, in its order: a source as it is handed.

    A value read whole, one that is not an object (``None`` included) and any value when ``reads`` is ``None`` (not
    a source) are the same object as given.
    """
    if not isinstance(value, Mapping) or reads is None or reads.whole:
        return value
    return {key: narrowed(entry, reads.children[key]) for key, entry in value.items() if key in reads.children}


def narrowed_first(value: Any, reads: SourceReads | None) -> Any:
    """As :func:`narrowed` at the first level only: each entry ``reads`` names is the same object as in ``value``."""
    if not isinstance(value, Mapping) or reads is None or reads.whole:
        return value
    return {key: entry for key, entry in value.items() if key in reads.keys}


def handed_variables(
    values: Mapping[str, Any], reads: ReadSet, *, cut: Callable[[Any, SourceReads | None], Any] = narrowed
) -> dict[str, Any]:
    """The variables a program is handed, by name without ``$``: every one of ``values`` stays bound.

    A variable the program never evaluates is bound to ``None``; one it evaluates holds only what it reads,
    as ``cut`` narrows it (:func:`narrowed` or :func:`narrowed_first`). A program the analysis could not read is handed
    every value whole.
    """
    if reads.fallback_reason is not None:
        return dict(values)
    return {
        name: cut(value, reads.variables[name]) if name in reads.variables else None for name, value in values.items()
    }
