"""The run-kind answer of a dispatch whose tool declares no run kind: a ``tool`` run."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tai42_contract.tools import ToolRunKind


async def declares_no_run_kind(_key: str) -> ToolRunKind:
    """Answer ``tool`` for every key."""
    return "tool"
