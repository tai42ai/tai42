"""The ``jq_library`` backup section: the jq library whole — the uploaded files and every template's jq file.

An archived library builds only as the whole set of its files: an uploaded file may call a def a template's jq file
defines, a template's program a def of an uploaded file or of another template's file. So the section carries every
file under the library place, each under its key relative to the place: an uploaded file with its ownership, its text
as typed and the copy the library builds from, a template's jq file with its copy alone. A restore writes them as ONE
checked library write: one library of every archived copy as it is, no template rendered, each file's defs compiled as
its archived owner's, then one commit and one fleet eviction. An archived file that does not compile is restored with
the others and noted in the report: the programs that call it are refused until it is written again. The template
documents are the ``states`` section's, which restores after this one and proves each archived document against the
library this one leaves. A refused unit reports every archived file skipped with the cause, with nothing written.
Nothing the archive lacks is deleted. A template whose file lands while the ``states`` section refuses its document
keeps its stored document beside the new file until the next write of that template, the refusal in the ``states``
report.

``overwrite`` writes every archived file; ``skip`` only the files the target does not hold.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.backup import BackupSectionReport
from tai42_kit.backup.import_mode import current_import_mode
from tai42_kit.backup.payload import read_payload_version
from tai42_kit.backup.report import section_report
from tai42_kit.utils.data.jq_errors import JqLibraryError

from tai42_skeleton.jq_library.backup import ArchivedLibraryFiles, export_files
from tai42_skeleton.jq_library.store import write_library_files
from tai42_skeleton.jq_library.writes import checked_library_write
from tai42_skeleton.template.errors import HolderUnreadableError, NoStorageProviderError, StoredObjectHeldError

_SECTION = "jq_library"
_VERSION = 4
_AS_ARCHIVED = "it is restored as archived, and what it defines does not run until it is written again"

# What a refused unit raises: the library refusing, no storage provider for a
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


async def import_jq_library(payload: dict[str, Any]) -> BackupSectionReport:
    """The section importer: the archived files written as one checked library write.

    ``created``/``updated`` count the files landed, one stored with its archived text included;
    ``details["files"]`` carries ``created``, ``updated`` and ``skipped_existing``; ``notes`` names each file landed
    that does not compile. A refused unit reports its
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
        async with files.held(), checked_library_write(files.changes, archived=files.records) as write:
            section_report(report)
            report.notes += [f"{refusal}; {_AS_ARCHIVED}" for refusal in write.refusals]
            if overwrite:
                for file_id in files.stored - write.changes.keys():
                    landed(file_id)
            else:
                tally["skipped_existing"] = len(files.stored)
            records = files.records_to_store(write.sources.files)
            await write.commit(
                on_stored=landed, store_records=(lambda: write_library_files(records, ())) if records else None
            )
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
    "export_jq_library",
    "import_jq_library",
    "register_jq_library_backup_section",
]
