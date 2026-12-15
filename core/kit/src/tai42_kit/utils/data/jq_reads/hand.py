"""What a jq program is handed: each source cut to the entries its read set says it reads.

A program handed these runs as it runs on the whole data (:mod:`~tai42_kit.utils.data.jq_reads.evaluator`, soundness
of the read set): the entries it is not handed are ones it never reads.
"""

from collections.abc import Mapping
from typing import Any

from tai42_kit.utils.data.jq_reads.facts import ReadSet, SourceReads

__all__ = ["handed_variables", "narrowed"]


def narrowed(value: Any, reads: SourceReads | None) -> Any:
    """Only the entries ``reads`` names of the object ``value``, in its order: a source as the program is handed it.

    Whole when ``reads`` is ``None`` (not a source) or whole; a value that is not an object (``None`` included) as it
    is.
    """
    if not isinstance(value, Mapping) or reads is None or reads.whole:
        return value
    return {key: entry for key, entry in value.items() if key in reads.keys}


def handed_variables(values: Mapping[str, Any], reads: ReadSet) -> dict[str, Any]:
    """The variables a program is handed, by name without ``$``: every one of ``values`` stays bound.

    A variable the program never evaluates is bound to ``None``; one it evaluates holds only the entries it reads
    (:func:`narrowed`). A program the analysis could not read is handed every value whole.
    """
    if reads.fallback_reason is not None:
        return dict(values)
    return {
        name: narrowed(value, reads.variables[name]) if name in reads.variables else None
        for name, value in values.items()
    }
