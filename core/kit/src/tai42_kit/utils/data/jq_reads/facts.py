"""What the read analysis learns of one jq program: the paths it reads of each source (:mod:`.program` computes it)."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

__all__ = ["ReadSet", "SourceReads"]


@dataclass(frozen=True)
class SourceReads:
    """What a program reads of one value, a source or an entry below one: entries by literal key, or the value whole.

    The reads of a source are a tree of literal keys, each node either whole or open to its :attr:`children`.
    """

    keys: frozenset[str]
    """The keys read by a literal path step: the names of :attr:`children`."""
    whole: bool
    """The whole value may be read; it then names no key."""
    children: Mapping[str, "SourceReads"] = field(default_factory=dict)
    """What is read of the entry at each of :attr:`keys`."""

    @classmethod
    def of(cls, children: Mapping[str, "SourceReads"]) -> "SourceReads":
        """The reads of a value of which only the entries ``children`` are read."""
        return cls(frozenset(children), whole=False, children=children)

    def union(self, other: "SourceReads") -> "SourceReads":
        """What either of two programs reads of the value."""
        if self.whole or other.whole:
            return _WHOLE
        children = dict(self.children)
        for key, reads in other.children.items():
            children[key] = children[key].union(reads) if key in children else reads
        return SourceReads.of(children)


_WHOLE = SourceReads(frozenset(), whole=True)


@dataclass(frozen=True)
class ReadSet:
    """What one jq program reads of its ``.``, or of each field of ``.`` its caller names, and of each variable."""

    document: SourceReads | None
    """The ``.`` itself, when the caller names no fields; else ``None``."""
    fields: Mapping[str, SourceReads]
    """By the field names the caller gives."""
    variables: Mapping[str, SourceReads]
    """By variable name without ``$``: each variable the program evaluates. Empty when the analysis fell back."""
    fallback_reason: str | None
    """The first construct outside the analysed subset, when the program could not be bounded; it then reads every
    source whole."""

    @classmethod
    def whole(cls, reason: str, *, fields: Iterable[str] | None = None) -> "ReadSet":
        """The reads of a program the analysis cannot bound: every source whole, for ``reason``."""
        return cls(
            document=_WHOLE if fields is None else None,
            fields=dict.fromkeys(fields or (), _WHOLE),
            variables={},
            fallback_reason=reason,
        )

    def union(self, other: "ReadSet") -> "ReadSet":
        """What either of two programs over the same sources reads.

        A variable is read as either program reads it; when either fell back, every variable may be read whole, so
        the union names none and keeps the first fallback reason.
        """
        fallback_reason = self.fallback_reason or other.fallback_reason
        variables: dict[str, SourceReads] = {}
        if fallback_reason is None:
            for name, reads in (*self.variables.items(), *other.variables.items()):
                variables[name] = variables[name].union(reads) if name in variables else reads
        document = (
            self.document.union(other.document)
            if self.document is not None and other.document is not None
            else self.document or other.document
        )
        fields = dict(self.fields)
        for name, reads in other.fields.items():
            fields[name] = fields[name].union(reads) if name in fields else reads
        return ReadSet(document=document, fields=fields, variables=variables, fallback_reason=fallback_reason)
