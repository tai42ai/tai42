"""The rule of a name a person or a plugin chooses and tools are served under or by."""

from __future__ import annotations

from typing import Final

#: What stands between the prefix and the own name of a served name.
SERVED_JOIN: Final = "__"


def chosen_name_refusal(kind: str, name: str) -> str | None:
    """The refusal of ``name``, a chosen name of ``kind``, ``None`` when sound.

    A chosen name holds no ``__`` and does not end in ``_``: a served name splits once, at its first ``__``.
    """
    if SERVED_JOIN in name or name.endswith("_"):
        return f"{kind} name {name} must not hold {SERVED_JOIN} or end in _"
    return None


__all__ = ["SERVED_JOIN", "chosen_name_refusal"]
