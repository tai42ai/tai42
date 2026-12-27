"""The fleet's eviction of the jq library: every process drops the library it holds."""

from __future__ import annotations

from typing import Final

from tai42_contract.app import tai42_app

from tai42_skeleton.app.bus.ops import EvictTemplate
from tai42_skeleton.jq_library.places import LIBRARY_DIR_ID

__all__ = ["LIBRARY_EVICTION", "evict_library"]

LIBRARY_EVICTION: Final = EvictTemplate(op="evict_template", path=LIBRARY_DIR_ID, prefix=True)
"""The fleet op every change of the library publishes."""


async def evict_library() -> None:
    """Drop the held library in this process, then in every other."""
    from tai42_skeleton.operations._broadcast import broadcast_after_change

    async def drop() -> None:
        tai42_app.storage.resource_manager.evict_dir(LIBRARY_DIR_ID)

    await broadcast_after_change(LIBRARY_EVICTION, drop)
