"""What a dispatch is answered of a tool that declares neither a run kind nor a turn timeout."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tai42_contract.tools import ToolRunKind


async def declares_no_run_kind(_key: str) -> ToolRunKind:
    """Answer ``tool`` for every key."""
    return "tool"


async def declares_no_turn_timeout(_key: str) -> None:
    """Answer ``None`` for every key."""
