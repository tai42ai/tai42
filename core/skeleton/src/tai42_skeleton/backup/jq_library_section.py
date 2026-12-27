"""The ``jq_library`` backup section: the jq library whole — the uploaded files and every template's jq file.

An archived library verifies only as the whole set of its files: an uploaded file may call a def a template's jq
file defines, a template's program a def of an uploaded file or of another template's file. So the section carries
every file under the library place, each under its key relative to the place, and a restore writes them as ONE
checked library write: one library of every file as the restoring administrator renders it, every stored template
whose file the write does not name compiled against it, then one commit and one fleet eviction. The template
documents are the ``states`` section's, which restores after this one and proves each archived document against the
library this one leaves. A refused unit reports every archived file skipped with the cause, with nothing written.
Nothing the archive lacks is deleted. A template whose file lands while the ``states`` section refuses its document
keeps its stored document beside the new file until the next write of that template, the refusal in the ``states``
report.

``overwrite`` writes every archived file; ``skip`` only the files the target does not hold.

:func:`restored_library` answers the library files' texts the restore in progress leaves and the library they make,
so a check made before this section runs, such as the storage section's stored-text check, judges on the library as
the restore leaves it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from tai42_contract.backup import BackupSectionReport
from tai42_kit.backup.import_mode import current_import_mode
from tai42_kit.backup.payload import BackupPayloadVersionError, read_payload_version
from tai42_kit.backup.report import section_report
from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_library import JqLibrary

from tai42_skeleton.backup.registry import restored_view
from tai42_skeleton.jq_library import checked_library_write, library_after, library_changes, library_texts_after
from tai42_skeleton.jq_library.backup import ArchivedLibraryFiles, export_files
from tai42_skeleton.template.errors import HolderUnreadableError, NoStorageProviderError, StoredObjectHeldError

_SECTION = "jq_library"
_VERSION = 3

# What a refused unit raises: the library refusing (a stored template it breaks included), no storage provider for a
# file, or a stored object holding a file.
_REFUSALS = (JqLibraryError, NoStorageProviderError, StoredObjectHeldError, HolderUnreadableError)


async def export_jq_library() -> dict[str, Any]:
    """The section exporter: every file under the library place, by its key relative to the place."""
    return {"version": _VERSION, "files": await export_files()}


def _read(payload: dict[str, Any]) -> tuple[bool, ArchivedLibraryFiles]:
    """The payload as the import mode reads it: whether it overwrites, and its files.

    A payload of another version, or of a malformed shape, raises.
    """
    read_payload_version(payload, supported=_VERSION, section=_SECTION)
    overwrite = current_import_mode() == "overwrite"
    return overwrite, ArchivedLibraryFiles(payload.get("files"), overwrite=overwrite)


@dataclass(frozen=True)
class RestoredLibrary:
    """What the ``jq_library`` restore in progress leaves: the library files' authored texts, and the library.

    ``files`` are the stored files' texts by file id, the restore's changes applied, read once; ``library`` is the
    library they make, ``None`` where it refuses, so the importer writes nothing; ``files`` are then ``{}`` where
    their own read is what refuses.
    """

    files: Mapping[str, str]
    library: JqLibrary | None


async def restored_library() -> RestoredLibrary | None:
    """What the ``jq_library`` restore in progress leaves; ``None`` outside one, or when its payload puts nothing.

    Read as the importer reads its payload, against the store as the import found it: the texts the importer's write
    leaves (:func:`~tai42_skeleton.jq_library.library_changes`,
    :func:`~tai42_skeleton.jq_library.library_texts_after`) and the library
    :func:`~tai42_skeleton.jq_library.library_after` builds of them, with the texts the ``storage`` restore writes in
    place. A payload the importer refuses whole, and files no storage provider can store, put nothing; the importer
    reports them.
    """
    return await restored_view(_SECTION, _library_left)


async def _library_left(payload: Any) -> RestoredLibrary | None:
    from tai42_skeleton.backup.storage_section import restored_texts

    if not isinstance(payload, dict):
        return None
    try:
        _overwrite, archived = _read(payload)
        changes = await library_changes(archived.changes)
    except (BackupPayloadVersionError, TypeError, ValueError, NoStorageProviderError):
        return None
    try:
        files = await library_texts_after(changes)
    except JqLibraryError:
        return RestoredLibrary({}, None)
    try:
        library = await library_after(files, standing_in=await restored_texts())
    except JqLibraryError:
        return RestoredLibrary(files, None)
    return RestoredLibrary(files, library)


async def import_jq_library(payload: dict[str, Any]) -> BackupSectionReport:
    """The section importer: the archived files written as one checked library write.

    ``created``/``updated`` count the files landed, one stored with its archived text included;
    ``details["files"]`` carries ``created``, ``updated`` and ``skipped_existing``. A refused unit reports its
    refusal as the one error and every archived file as skipped, with nothing written. A write that fails part-way
    raises, the report kept with the files stored before it. A payload of any other version, or of a malformed
    shape, raises.
    """
    overwrite, files = _read(payload)
    tally = {"created": 0, "updated": 0, "skipped_existing": 0}
    report = BackupSectionReport(details={"files": tally})

    def landed(file_id: str) -> None:
        tally["updated" if file_id in files.stored else "created"] += 1
        report.created, report.updated = tally["created"], tally["updated"]

    try:
        async with checked_library_write(files.changes) as write:
            section_report(report)
            if overwrite:
                for file_id in files.stored - write.changes.keys():
                    landed(file_id)
            else:
                tally["skipped_existing"] = len(files.stored)
            await write.commit(on_stored=landed)
    except _REFUSALS as exc:
        return BackupSectionReport(
            skipped=len(files.files),
            errors=[f"jq library: {exc}"],
            details={"files": {"created": 0, "updated": 0, "skipped_existing": 0}},
        )
    return report


def register_jq_library_backup_section(registry: Any) -> None:
    """Register the ``jq_library`` section on ``registry``, after ``storage`` and before ``states``."""
    registry.register_section(_SECTION, export_jq_library, import_jq_library, secret=False)


__all__ = [
    "RestoredLibrary",
    "export_jq_library",
    "import_jq_library",
    "register_jq_library_backup_section",
    "restored_library",
]
