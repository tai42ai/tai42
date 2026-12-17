"""The jq library's place in a backup: left out of the storage section, its uploaded files in and out of an archive.

The library is one thing: its files are checked together and against every stored jq program before any is written.
So the storage section never copies the place object by object (:func:`declare_library_prefix_marks` marks it not
backed up). The backup section that carries the library reads the uploaded files with :func:`export_files` and
restores them, beside the stored programs checked against them, through the one checked library write, with
:class:`ArchivedLibraryFiles` as the files' part of that write.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app

from tai42_skeleton.jq_library.places import JQ_FILE_SUFFIX, LIBRARY_DIR_ID, LIBRARY_FILES_DIR_ID, uploaded_file_id
from tai42_skeleton.jq_library.writes import JqLibraryChanges, checked_library_files, stored_text

_FILES_PREFIX = f"{LIBRARY_FILES_DIR_ID}/"


def declare_library_prefix_marks() -> None:
    """Mark the jq library's place not backed up for this serving epoch; the library's own section carries it."""
    tai42_app.storage.mark_not_backed_up(f"{LIBRARY_DIR_ID}/")


async def export_files() -> dict[str, str]:
    """Every uploaded library file's text under its key relative to the files directory; none without a provider."""
    manager = tai42_app.storage.resource_manager
    if not manager.has_provider:
        return {}
    files: dict[str, str] = {}
    for file_id in sorted(await manager.list_resources(LIBRARY_FILES_DIR_ID)):
        if not file_id.endswith(JQ_FILE_SUFFIX):
            continue
        text = await stored_text(manager, file_id)
        if text is not None:
            files[file_id.removeprefix(_FILES_PREFIX)] = text
    return files


class ArchivedLibraryFiles:
    """Archived uploaded files, as the changes their restore makes of the stored library.

    ``overwrite`` writes every archived file; otherwise only the files the store does not hold. Nothing is deleted.
    """

    def __init__(self, files: object, *, overwrite: bool) -> None:
        """Read ``files``, each key relative to the files directory; a bad shape raises ``TypeError``/``ValueError``."""
        self.files = {uploaded_file_id(key): text for key, text in checked_library_files(files).items()}
        self.overwrite = overwrite
        self.stored: frozenset[str] = frozenset()
        """The archived files the store held when the write listed it."""

    def changes(self, stored: frozenset[str]) -> JqLibraryChanges:
        """The changes of the restore against the ``stored`` ids, recording which archived files are stored."""
        self.stored = frozenset(file_id for file_id in self.files if file_id in stored)
        return {file_id: text for file_id, text in self.files.items() if self.overwrite or file_id not in stored}


__all__ = ["ArchivedLibraryFiles", "declare_library_prefix_marks", "export_files"]
