"""The removal of jq library files with the account that owned what they belong to."""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager

from tai42_contract.app import tai42_app

from tai42_skeleton.jq_library.writes import LIBRARY_LOCK_NAME


@asynccontextmanager
async def library_files_removed(file_ids: Collection[str]) -> AsyncIterator[None]:
    """Hold the library lock, delete the stored files ``file_ids``, and run the body, which deletes their records.

    No holder is asked and nothing of the library is compiled. The records go last, so a removal cut short is run
    again from them. The body evicts the library.
    """
    from tai42_skeleton.app import instance

    manager = tai42_app.storage.resource_manager
    async with instance.app.bus.exclusive(LIBRARY_LOCK_NAME):
        if manager.has_provider:
            await manager.remove_objects_unasked(sorted(file_ids))
        yield


__all__ = ["library_files_removed"]
