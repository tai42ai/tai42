"""The ``presets`` facet of a test's app, over presets a test stores."""

from __future__ import annotations

from typing import Any

from tai42_contract.presets import PresetNotFoundError, PresetOwnership

__all__ = ["StoredPresets"]


class StoredPresets:
    """The facet and its ``store``, answering each preset's owner and fixed arguments; an absent name raises."""

    def __init__(self) -> None:
        """Start with no preset stored."""
        self.store = self
        self._presets: dict[str, tuple[str, dict[str, Any]]] = {}

    def put(self, name: str, *, owner: str, fixed_kwargs: dict[str, Any] | None = None) -> None:
        """Store ``name`` as ``owner``'s, fixing ``fixed_kwargs``, in place of what stood under the name."""
        self._presets[name] = owner, fixed_kwargs or {}

    def remove(self, name: str) -> None:
        """Delete the preset ``name``."""
        del self._presets[name]

    async def preset_ownership(self, name: str) -> PresetOwnership:
        """The ownership of ``name``."""
        return PresetOwnership(owner=self._read(name)[0])

    async def get_active_kwargs(self, name: str) -> dict[str, Any]:
        """The arguments ``name`` fixes."""
        return self._read(name)[1]

    def _read(self, name: str) -> tuple[str, dict[str, Any]]:
        if name not in self._presets:
            raise PresetNotFoundError(name)
        return self._presets[name]
