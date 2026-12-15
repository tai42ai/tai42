"""The facts the read analysis learns of one jq program under one typing (:mod:`.program` computes them)."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import NamedTuple

from tai42_kit.utils.data.jq_reads.paths import PathSegment
from tai42_kit.utils.data.jq_reads.schema_fields import FieldDecl
from tai42_kit.utils.data.jq_reads.syntax import JqLiteral
from tai42_kit.utils.data.jq_reads.values import Origin

__all__ = ["Analysis", "ConstantComparison", "IndexFailure", "ReadSet", "SourceReads"]


@dataclass(frozen=True)
class SourceReads:
    """What a program reads of one source: its entries by literal key, or the source whole."""

    keys: frozenset[str]
    """Keys read by a literal path step."""
    whole: bool
    """The whole source may be read."""

    def union(self, other: "SourceReads") -> "SourceReads":
        """What either of two programs reads of the source."""
        return SourceReads(self.keys | other.keys, self.whole or other.whole)


_WHOLE = SourceReads(frozenset(), whole=True)


@dataclass(frozen=True)
class ReadSet:
    """What one jq program reads of its ``.``, of each declared field of ``.`` and of each variable."""

    document: SourceReads | None
    """The ``.`` itself by its top-level keys, when the typing declares it a source; else ``None``."""
    fields: Mapping[str, SourceReads]
    """By declared field name."""
    variables: Mapping[str, SourceReads]
    """By variable name without ``$``: each variable the program evaluates. Empty when the analysis fell back."""
    fallback_reason: str | None
    """The first construct outside the analysed subset, when the program could not be bounded; it then reads every
    source whole."""

    @classmethod
    def whole(cls, reason: str, *, document: bool, fields: Iterable[str]) -> "ReadSet":
        """The reads of a program the analysis cannot bound: every source whole, for ``reason``."""
        return cls(
            document=_WHOLE if document else None,
            fields=dict.fromkeys(fields, _WHOLE),
            variables={},
            fallback_reason=reason,
        )

    def union(self, other: "ReadSet") -> "ReadSet":
        """What either of two programs under one typing reads.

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


class IndexFailure(NamedTuple):
    """A path step jq raises on.

    An alternative of its input the step cannot index, while no non-``null`` alternative reached by the same read is
    one it can.
    """

    origin: Origin | None
    """The read path of the indexed value, or ``None`` for a computed value."""
    step: PathSegment
    """The step: a key, or an element step (a number index as written, ``""`` for an iteration, ``a:b`` for a
    slice)."""
    category: str
    """The category of the indexed value."""


class ConstantComparison(NamedTuple):
    """An ``==`` / ``!=`` against a scalar literal whose result is the same on every run."""

    origin: Origin | None
    """The read path of the operand, or ``None`` for a computed operand."""
    decl: FieldDecl | None
    """The operand's declared facts, when it is a schema-typed field."""
    op: str
    literal: JqLiteral
    kind: str
    """``cross_type`` (a scalar field vs a literal of another category), ``enum`` (a literal outside the field's
    declared ``enum``) or ``container`` (an array or an object vs a scalar literal)."""
    categories: frozenset[str]
    """The operand's non-``null`` categories."""


class Analysis(NamedTuple):
    """What one jq program reads, and where it provably fails or is constant, under one typing."""

    reads: ReadSet
    index_failures: tuple[IndexFailure, ...]
    constant_comparisons: tuple[ConstantComparison, ...]
