"""The jq library's files in and out of a backup archive.

The library is one thing: its files — the uploaded files and every state template's jq file — are checked together
and against every stored jq program before any is written. The storage section carries the stored files alone, and
the library's files are none. The backup section that carries the library reads its files with :func:`export_files`,
each under its key relative to the library place, and restores them through the one checked library write, with
:class:`ArchivedLibraryFiles` as that write's changes.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app

from tai42_skeleton.jq_library.places import LIBRARY_DIR_ID, check_library_file_ids, place_file_id
from tai42_skeleton.jq_library.reads import stored_ids, stored_text
from tai42_skeleton.jq_library.writes import JqLibraryChanges, checked_library_files

_PLACE_PREFIX = f"{LIBRARY_DIR_ID}/"


async def export_files() -> dict[str, str]:
    """Every library file's text under its key relative to the library place; none without a provider.

    A file under the place that is no ``.jq`` file refuses the export as it refuses the library.
    """
    manager = tai42_app.storage.resource_manager
    if not manager.has_provider:
        return {}
    file_ids = sorted(await stored_ids(manager, LIBRARY_DIR_ID))
    check_library_file_ids(file_ids)
    files: dict[str, str] = {}
    for file_id in file_ids:
        text = await stored_text(manager, file_id)
        if text is not None:
            files[file_id.removeprefix(_PLACE_PREFIX)] = text
    return files


class ArchivedLibraryFiles:
    """Archived library files, as the changes their restore makes of the stored library.

    ``overwrite`` writes every archived file; otherwise only the files the store does not hold. Nothing is deleted.
    """

    def __init__(self, files: object, *, overwrite: bool) -> None:
        """Read ``files``, each key relative to the library place; a bad shape raises ``TypeError``/``ValueError``."""
        self.files = {place_file_id(key): text for key, text in checked_library_files(files).items()}
        self.overwrite = overwrite
        self.stored: frozenset[str] = frozenset()
        """The archived files the store held when the write listed it."""

    def changes(self, stored: frozenset[str]) -> JqLibraryChanges:
        """The changes of the restore against the ``stored`` ids, recording which archived files are stored."""
        self.stored = frozenset(file_id for file_id in self.files if file_id in stored)
        return {file_id: text for file_id, text in self.files.items() if self.overwrite or file_id not in stored}


__all__ = ["ArchivedLibraryFiles", "export_files"]
