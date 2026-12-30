"""The walk from a tool's name to the tool it runs, through the presets and extension branches over it."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from tai42_contract.presets import PresetBody


class _Presets(Protocol):
    def is_registered(self, name: str) -> bool: ...

    def get_spec(self, name: str) -> PresetBody: ...


class _Branches(Protocol):
    def base_of(self, name: str) -> str: ...


def settle_name(name: str, *, presets: _Presets | None, branches: _Branches | None) -> str:
    """Follow ``name`` to the tool it settles on: a preset to its base tool, a branch to its tool, until it stays.

    A link whose map is ``None`` is not followed. A cycle ends at the first name met again.
    """
    current = name
    seen: set[str] = set()
    while current not in seen:
        seen.add(current)
        if presets is not None and presets.is_registered(current):
            current = presets.get_spec(current).base_tool
        elif branches is not None:
            current = branches.base_of(current)
    return current
