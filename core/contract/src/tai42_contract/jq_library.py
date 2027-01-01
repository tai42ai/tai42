"""What the jq library takes from outside its files: a function as its jq text, with the values the text reads."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any


def canonical_json(value: Any) -> bytes:
    """The JSON text two equal values share, in UTF-8: its keys sorted, no space.

    Raises ``TypeError`` naming the cause for a value that is no JSON, or that holds a string which is no Unicode text,
    as one with a lone surrogate is.
    """
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    except (TypeError, UnicodeEncodeError) as exc:
        raise TypeError(f"the value is no JSON: {exc}") from exc


def digest_of_values(values: Mapping[str, Any]) -> str:
    """sha256 over the names of ``values``, sorted, and the canonical JSON of each.

    Raises ``TypeError`` for a value that is no JSON, as :func:`canonical_json` does.
    """
    return hashlib.sha256(canonical_json(dict(values))).hexdigest()


@dataclass(frozen=True, eq=False)
class FunctionText:
    """A function a jq library takes as its text, whose faults refuse only the programs that call it.

    Two are equal when every field is, their values by :attr:`values_digest`.
    """

    name: str
    arity: int
    text: str
    """Its jq text, ``def`` to ``;``."""
    source: str
    """What it comes from, as a message names it."""
    owner: str | None = None
    """The principal whose view of the library its calls are read in; ``None`` for the view it is composed in."""
    values: Mapping[str, Any] = field(default_factory=dict[str, Any])
    """The JSON values its text reads as ``$name``, by name.

    They are bound to the whole of every program that composes this function, as jq's ``--argjson`` binds a named
    argument: a constant of the program, converted once at its compile and shared by every read in it. A program whose
    own variables name one is refused at its compile. A name under a prefix the library reserves is the functions' own:
    a program that names one, or that reaches a def naming one its values do not give, is refused. Under any other name
    the program's text and every def composed with it read the value too, so a plugin keeps its function's values its
    own by naming them under a reserved prefix. Two values are the same value when their canonical JSON is: ``1``,
    ``true`` and ``1.0`` are three values, as the text of a program tells them apart.
    """

    @property
    def key(self) -> str:
        """Its ``name/arity``."""
        return f"{self.name}/{self.arity}"

    @cached_property
    def values_digest(self) -> str:
        """The digest of its values (:func:`digest_of_values`); raises ``TypeError`` for one that is no JSON."""
        return digest_of_values(self.values)

    def _identity(self) -> tuple[str, int, str, str, str | None, str]:
        return self.name, self.arity, self.text, self.source, self.owner, self.values_digest

    def __eq__(self, other: object) -> bool:
        """Whether ``other`` is the same function, of the same source, owner and values."""
        if not isinstance(other, FunctionText):
            return NotImplemented
        return self._identity() == other._identity()

    def __hash__(self) -> int:
        """The hash of what :meth:`__eq__` compares."""
        return hash(self._identity())
