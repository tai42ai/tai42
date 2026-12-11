"""What a consumer tells the read analysis about the data a program runs over.

A :class:`Typing` declares the program's sources (its ``.``, top-level fields of ``.``, its variables), what each
holds, how deeper reads are typed, and the calls it models. :class:`DocumentTyping` is the typing of a program over one
JSON document with named variables, of which nothing more is known.
"""

import dataclasses
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from tai42_kit.utils.data.jq_reads.paths import PathSegment
from tai42_kit.utils.data.jq_reads.schema_fields import FieldDecl
from tai42_kit.utils.data.jq_reads.values import ANY, Origin, Value

__all__ = ["DocumentTyping", "FunctionModel", "SourceType", "Typing"]


@dataclass(frozen=True)
class SourceType:
    """What a top-level field of ``.`` or a variable holds."""

    categories: frozenset[str]
    """Its jq value categories; :data:`~tai42_kit.utils.data.jq_reads.values.ANY` when unknown."""
    entries: Mapping[str, frozenset[str]] | None = None
    """The categories of each known key, when it is an object of known keys."""
    unknown: frozenset[str] = ANY
    """The categories of a key not in :attr:`entries`."""
    source: bool = True
    """Its reads are recorded in the read set. A field that is not a source is only typed: an index, an iteration or
    an assignment of it is typed like any read below a source."""
    followed: bool = False
    """An index, an iteration or an assignment of the source reads it whole and keeps the read path, so the typing
    and a listener follow the reads below it; a source not followed is read whole there and its read path ends."""


@dataclass(frozen=True)
class FunctionModel:
    """A call the consumer models: what it yields and which variable entries it reads.

    Each argument is given as the key it names when it is a string literal, else an
    :class:`~tai42_kit.utils.data.jq_reads.paths.ElementStep` (any key). The call's input and the outputs of its
    arguments are read whole, as for any builtin call, before the model is asked.
    """

    result: Callable[[Sequence[PathSegment]], Value]
    """The value the call yields."""
    variable_reads: Callable[[Sequence[PathSegment]], Mapping[str, PathSegment]]
    """The entry of each variable (by name without ``$``) the call reads: a key, or an element step for the whole
    variable."""


class Typing(Protocol):
    """The sources of a program and their types, as the read analysis asks for them."""

    @property
    def document(self) -> bool:
        """``.`` itself is a source, its top-level keys read off it."""
        ...

    @property
    def closed(self) -> bool:
        """``.`` holds only the declared :attr:`fields`: any other top-level key reads ``null``."""
        ...

    @property
    def fields(self) -> Mapping[str, SourceType]:
        """The declared top-level fields of ``.``."""
        ...

    @property
    def variables(self) -> Mapping[str, SourceType]:
        """The declared variables, by name without ``$``; an undeclared one holds a value of unknown category."""
        ...

    def field(self, origin: Origin) -> frozenset[str]:
        """The categories of the value read at ``origin`` by a key step; ``ANY`` when unknown."""
        ...

    def element(self, origin: Origin) -> frozenset[str]:
        """The categories of an element of the array read at ``origin``; ``ANY`` when unknown."""
        ...

    def declaration(self, origin: Origin) -> FieldDecl | None:
        """The declared facts of the field read at ``origin``, or ``None`` when it is untyped."""
        ...

    def function(self, name: str, arity: int) -> FunctionModel | None:
        """The model of a call of ``name/arity``, or ``None`` when the call is not modelled."""
        ...


@dataclass(frozen=True)
class DocumentTyping:
    """A program over one JSON document: ``.`` is the source, its variables are named values of unknown type."""

    document: bool = True
    closed: bool = False
    fields: Mapping[str, SourceType] = dataclasses.field(default_factory=dict)
    variables: Mapping[str, SourceType] = dataclasses.field(default_factory=dict)

    def field(self, origin: Origin) -> frozenset[str]:
        """Nothing is known below ``.``."""
        return ANY

    def element(self, origin: Origin) -> frozenset[str]:
        """Nothing is known of an element."""
        return ANY

    def declaration(self, origin: Origin) -> FieldDecl | None:
        """No field is declared."""
        return None

    def function(self, name: str, arity: int) -> FunctionModel | None:
        """No call is modelled."""
        return None
