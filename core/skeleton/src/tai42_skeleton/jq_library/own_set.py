"""The write of one owner's set of uploaded jq library files: created, edited and deleted together."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from tai42_contract.ownership import OwnershipAct, created_ownership
from tai42_contract.states.ownership import JQ_LIBRARY_FILE_KIND

from tai42_skeleton.app.bus.models import FleetResult
from tai42_skeleton.jq_library.places import uploaded_file_id
from tai42_skeleton.jq_library.store import JqLibraryFile, list_library_files, write_library_files
from tai42_skeleton.jq_library.writes import (
    JqLibraryChanges,
    StoredLibraryFiles,
    checked_library_write,
    rendered_library_files,
)
from tai42_skeleton.ownership.check import acting_owns, check_acts
from tai42_skeleton.ownership.owner_write import records_held
from tai42_skeleton.ownership.standing import creating_owner, read_owners_standing
from tai42_skeleton.ownership.transfer_settle import settle_transfers_on

__all__ = ["OwnSetWrite", "write_own_set"]


class _UnheldFileError(Exception):
    """A file of the acting principal's stands that the write does not hold: it was read before the file was theirs."""


@dataclass(frozen=True)
class OwnSetWrite:
    """What a write of an owner's set changed, each file by its key."""

    written: list[str]
    deleted: list[str]
    fleet: FleetResult | None


async def write_own_set(files: Mapping[str, str]) -> OwnSetWrite:
    """Make the acting principal's uploaded files exactly ``files``, each text as typed under its key.

    A key no file stands under is a create; one of a file they own its edit, and a file they own that is not in
    ``files`` is deleted. A key of another's file refuses the set as out of reach. A file whose text and copy both come
    out as stored is not written. Each record named, or owned by the principal, is held under its lock, read again
    under it, through the write; when a file came to be theirs meanwhile, the write starts again holding it too.
    """
    copies = await rendered_library_files({uploaded_file_id(key): text for key, text in files.items()})
    while True:
        try:
            return await _write_held(files, copies)
        except _UnheldFileError:
            continue


async def _write_held(files: Mapping[str, str], copies: Mapping[str, str]) -> OwnSetWrite:
    """One pass of the write, holding the records ``files`` names and those the principal owns as it starts."""
    names = files.keys() | {file.key for file in await list_library_files() if acting_owns(file)}
    async with records_held(JQ_LIBRARY_FILE_KIND, names) as share:
        standing = {file.key: file for file in await list_library_files() if file.key in names}
        await check_acts([(key, standing[key]) for key in files if key in standing], OwnershipAct.EDIT)
        owner = creating_owner(JQ_LIBRARY_FILE_KIND)
        if share is not None:
            await read_owners_standing(share, JQ_LIBRARY_FILE_KIND, (owner,))
            await settle_transfers_on(share.connection, JQ_LIBRARY_FILE_KIND.key, names, standing)

        def changes(stored: StoredLibraryFiles) -> JqLibraryChanges:
            own = {file.key for file in stored.sources.files.values() if acting_owns(file)}
            if not own <= names:
                raise _UnheldFileError
            return {**{uploaded_file_id(key): None for key in own}, **copies}

        async with checked_library_write(changes) as write:
            stored = {file.key: file for file in write.sources.files.values()}
            deleted = sorted(key for key, file in stored.items() if acting_owns(file) and key not in files)
            written = [
                _record(key, text, stored.get(key), owner)
                for key, text in sorted(files.items())
                if uploaded_file_id(key) in write.changes or key not in stored or stored[key].source != text
            ]
            if not written and not deleted:
                return OwnSetWrite([], [], None)
            fleet = await write.commit(store_records=lambda: write_library_files(written, deleted))
    return OwnSetWrite([file.key for file in written], deleted, fleet)


def _record(key: str, source: str, standing: JqLibraryFile | None, owner: str) -> JqLibraryFile:
    if standing is not None:
        return standing.model_copy(update={"source": source})
    return JqLibraryFile(**created_ownership(owner), key=key, source=source)
