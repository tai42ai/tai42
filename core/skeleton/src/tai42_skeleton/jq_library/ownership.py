"""The jq library file kind's ownership: its registration, each of whose writes evicts the library."""

from __future__ import annotations

from collections.abc import Sequence

from tai42_contract.ownership import OwnedKindRegistration, RecordOutOfReachError
from tai42_contract.states.ownership import JQ_LIBRARY_FILE_KIND
from tai42_kit.ownership import records_to_remove, whole_store_registration

from tai42_skeleton.jq_library.evictions import evict_library
from tai42_skeleton.jq_library.places import uploaded_file_id
from tai42_skeleton.jq_library.removal import library_files_removed
from tai42_skeleton.jq_library.store import (
    JqLibraryFile,
    list_library_files,
    write_library_file_ownership,
    write_library_files,
)


async def stored_library_file(key: str) -> JqLibraryFile:
    """The uploaded file ``key``; a file that does not stand is out of reach."""
    for file in await list_library_files():
        if file.key == key:
            return file
    raise RecordOutOfReachError(JQ_LIBRARY_FILE_KIND, key)


async def rewrite_library_file_ownership(file: JqLibraryFile) -> None:
    """Store ``file``'s ownership fields; a file that no longer stands is out of reach."""
    if not await write_library_file_ownership(file):
        raise RecordOutOfReachError(JQ_LIBRARY_FILE_KIND, file.key)
    await evict_library()


async def _read_all() -> list[tuple[str, JqLibraryFile]]:
    return [(file.key, file) for file in await list_library_files()]


async def _remove_with_owner(owner: str, names: Sequence[str]) -> list[str]:
    """Delete each file of ``names`` that is ``owner``'s, its defs with it; answer the names gone."""
    leaving = records_to_remove(owner, names, await _read_all())
    standing = [key for key, file in leaving.items() if file is not None]
    if standing:
        async with library_files_removed([uploaded_file_id(key) for key in standing]):
            await write_library_files((), standing)
    if leaving:
        # A removal cut short after its rows left the library as it was.
        await evict_library()
    return list(leaving)


def jq_library_file_registration() -> OwnedKindRegistration:
    """The jq library file kind's registration with the ownership registry."""
    return whole_store_registration(
        JQ_LIBRARY_FILE_KIND,
        read_all=_read_all,
        rewrite=lambda _key, _as_read, file: rewrite_library_file_ownership(file),
        remove_with_owner=_remove_with_owner,
        share_route="/api/jq-library/files/{key:path}/share",
        label=lambda file: file.key,
    )


__all__ = ["jq_library_file_registration", "rewrite_library_file_ownership", "stored_library_file"]
