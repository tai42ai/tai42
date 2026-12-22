"""The platform's own reads of the stored jq library's files, straight from the storage provider.

The library's files are platform objects: no record names them and no use check reads them. Their texts are read
once for every caller; each use renders them as its principal.
"""

from __future__ import annotations

from tai42_kit.utils.data.jq_errors import JqLibraryError

from tai42_skeleton.template.resource_manager import ResourceManager

__all__ = ["listed_file_text", "stored_ids", "stored_text"]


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


async def listed_file_text(manager: ResourceManager, file_id: str) -> str:
    """The stored text of the listed library file ``file_id``.

    Raises:
        JqLibraryError: the file is not stored, or is not UTF-8 text.
    """
    try:
        text = await stored_text(manager, file_id)
    except UnicodeDecodeError as exc:
        raise JqLibraryError(f"jq library file {file_id!r} is not UTF-8 text") from exc
    if text is None:
        raise JqLibraryError(f"jq library file {file_id!r} is not stored")
    return text
