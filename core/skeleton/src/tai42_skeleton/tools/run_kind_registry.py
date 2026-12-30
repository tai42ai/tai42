"""The process-wide registry of the run kind an outermost dispatch of each bound tool name starts.

Filled at bind time from a tool's ``TOOL_META_RUN_KIND`` declaration, for the tool and every in-process
branch of it, and as ``tool`` for a branch whose stack relocates execution, and emptied of a name when its
tool is removed; reset on every ``start()`` with the other per-tool registries so a reload re-registers cleanly.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tai42_contract.tools import ToolRunKind


class ToolRunKindRegistry:
    """The map ``bound tool name -> run kind`` of every bound tool recorded at bind."""

    def __init__(self) -> None:
        """Create an empty registry."""
        self._kinds: dict[str, ToolRunKind] = {}

    def register(self, name: str, kind: ToolRunKind) -> None:
        """Record that an outermost dispatch of bound tool ``name`` starts ``kind``."""
        self._kinds[name] = kind

    def unregister(self, name: str) -> None:
        """Forget ``name``, whose tool is no longer bound; a name not recorded is left as it is."""
        self._kinds.pop(name, None)

    def get(self, name: str) -> ToolRunKind | None:
        """The run kind recorded for bound tool ``name``, ``None`` where none is."""
        return self._kinds.get(name)

    def reset(self) -> None:
        """Clear every recorded name (called on each ``start()``)."""
        self._kinds.clear()
