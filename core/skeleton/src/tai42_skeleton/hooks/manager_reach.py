"""How the readers below the hooks managers reach the current one: a slot the app's assembly fills."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tai42_skeleton.hooks.managers.base_hooks_manager import BaseHooksManager

_hooks_manager_reader: Callable[[], BaseHooksManager] | None = None


def install_hooks_manager(reader: Callable[[], BaseHooksManager]) -> None:
    """Install ``reader``, the function that reads the current hooks manager."""
    global _hooks_manager_reader
    _hooks_manager_reader = reader


def hooks_manager() -> BaseHooksManager:
    """The current hooks manager, read at this moment so a settings reset is followed; raises with no reader."""
    if _hooks_manager_reader is None:
        raise RuntimeError("the hooks_manager slot of tai42_skeleton.hooks.manager_reach is not installed")
    return _hooks_manager_reader()


__all__ = ["hooks_manager", "install_hooks_manager"]
