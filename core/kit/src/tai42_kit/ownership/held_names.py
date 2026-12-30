"""The words a name a record holds is read as where nothing stands under it."""

from __future__ import annotations


def held_name_gone(noun: str, name: str) -> str:
    """What the held ``name`` of a thing called ``noun`` reads as once nothing stands under it."""
    return f"{noun} {name} does not exist (deleted)"


__all__ = ["held_name_gone"]
