"""Which of a set of names a tool is registered under."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    from tai42_skeleton.app.server import TaiMCP


async def registered_tools(app: TaiMCP, names: Iterable[str]) -> set[str]:
    """The names among ``names`` a tool of ``app`` is registered under, each distinct name looked up once.

    Whose reach a tool is in is not asked.
    """
    return {name for name in set(names) if await app.tools.has_tool(name)}


__all__ = ["registered_tools"]
