"""The stored file kind's registration with the ownership registry: the kind's acts over its records."""

from __future__ import annotations

from collections.abc import Sequence

from tai42_contract.ownership import OwnedKindRegistration, RecordOutOfReachError
from tai42_kit.ownership import whole_store_registration

from tai42_skeleton.operations.storage_provider import storage_provider
from tai42_skeleton.storage.ownership import FILE_KIND, StoredFileOwnership, stored_file_ownership


async def _rewrite(resource_id: str, as_read: StoredFileOwnership, ownership: StoredFileOwnership) -> None:
    from tai42_skeleton.storage.file_renders import write_file_readers

    async def write() -> None:
        async with stored_file_ownership().held([resource_id]) as held:
            if held.records.get(resource_id) != as_read:
                raise RecordOutOfReachError(FILE_KIND, resource_id)
            await held.put(resource_id, ownership)

    await write_file_readers(resource_id, write)


async def _read_all() -> list[tuple[str, StoredFileOwnership]]:
    if storage_provider() is None:
        return []
    return await stored_file_ownership().read_all()


async def _remove_with_owner(owner: str, names: Sequence[str]) -> list[str]:
    if storage_provider() is None:
        return list(names)
    from tai42_skeleton.operations.storage import remove_files_with_owner

    return await remove_files_with_owner(owner, names)


def stored_file_registration() -> OwnedKindRegistration:
    """The stored file kind's ownership registration, over the ownership store.

    With no storage provider registered the kind holds no stored file: it lists none, and an act
    naming one finds it out of reach.
    """
    return whole_store_registration(
        FILE_KIND,
        read_all=_read_all,
        rewrite=_rewrite,
        remove_with_owner=_remove_with_owner,
        share_route="/api/storage/resources/{resource_id:path}/share",
    )


__all__ = ["stored_file_registration"]
