"""The refusal of a name another publication holds."""

from __future__ import annotations

from tai42_skeleton.operations.errors import ConflictError


def name_taken(name: str, *, field: str = "name") -> ConflictError:
    """The refusal of ``name``, given in the body's ``field``, which a publication has."""
    return ConflictError(f"a publication named {name} exists", extra={"field": field})


__all__ = ["name_taken"]
