"""Settings cache-accessor protocol.

The concrete settings primitives (``TaiBaseSettings``, the ``settings_cache`` /
``register_settings_reset`` / ``reset_all_settings`` registry) are leaf code and
live in the implementing layer. This protocol names the seam the platform depends on: a
registry that can drop every cached settings singleton in one call (the live
reload soft-restart re-reads env then resets here).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, runtime_checkable


class SettingsAccessor[V](Protocol):
    """A cached zero-argument settings accessor."""

    def __call__(self) -> V:
        """Return the cached value, built on the first call."""
        ...

    def cache_clear(self) -> None:
        """Drop the cached value."""
        ...


@runtime_checkable
class SettingsCacheRegistry(Protocol):
    """The settings-cache reset seam."""

    def settings_cache[V](self, fn: Callable[[], V]) -> SettingsAccessor[V]:
        """Cache a zero-arg settings accessor and register it for global reset."""
        ...

    def register_settings_reset(self, fn: Callable[[], None]) -> Callable[[], None]:
        """Register a hook that resets settings-derived state on global reset."""
        ...

    def reset_all_settings(self) -> None:
        """Drop every registered settings cache, then run the reset hooks."""
        ...


__all__ = ["SettingsAccessor", "SettingsCacheRegistry"]
