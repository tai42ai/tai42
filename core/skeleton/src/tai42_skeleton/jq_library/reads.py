"""The platform's own reads of the stored jq library's files, straight from the storage provider.

The library's files are platform objects: no record names them and no use check reads them, and the library reads
them once for every caller.
"""

from __future__ import annotations

from tai42_skeleton.template.resource_manager import ResourceManager

__all__ = ["stored_ids", "stored_text"]


async def stored_ids(manager: ResourceManager, directory: str) -> frozenset[str]:
    """Every id stored under ``directory``, as the provider lists it."""
    return frozenset(await manager.provider.list(directory))


async def stored_text(manager: ResourceManager, file_id: str) -> str | None:
    """The stored text of the library file ``file_id``; ``None`` when it is not stored.

    A stored object that is not UTF-8 text raises the provider's ``UnicodeDecodeError``.
    """
    try:
        return await manager.provider.load(file_id)
    except FileNotFoundError:
        return None
