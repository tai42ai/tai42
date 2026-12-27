"""A read set written as the jq paths it holds, for a test to state."""

from collections.abc import Iterator

from tai42_kit.utils.data.jq_reads import ReadSet, SourceReads

FIELDS = ("left", "right")
"""The fields of the ``.`` a neutral consumer hands as sources of their own; it hands no other field."""


def paths(reads: ReadSet) -> set[str]:
    """Every path read: ``left.a`` for a value read whole, ``left.a?`` for one stepped to and used no further.

    A path starts with the field, with ``$name`` for a variable, or with nothing for the document. A source of which
    nothing is read has no path.
    """
    sources = {"": reads.document, **reads.fields, **{f"${name}": read for name, read in reads.variables.items()}}
    return {path for name, read in sources.items() if read is not None for path in _below(name, read)}


def _below(path: str, reads: SourceReads) -> Iterator[str]:
    if reads.whole:
        yield path or "."
    for key, child in reads.children.items():
        yield from [f"{path}.{key}?"] if child == SourceReads.of({}) else _below(f"{path}.{key}", child)
