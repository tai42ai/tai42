"""The ``jq_library`` backup section: the jq library and the state templates checked against it, as one unit.

An archived library verifies only as the whole set of its files: an uploaded file may call a def a template's jq
file defines, a template's program a def of an uploaded file or of another template's file. So the section carries
the uploaded files and every state template (its document with its jq file) together, and a restore writes them as
ONE checked library write (the states facet's ``put_templates``): one library of every file, every archived document
compiled under it, every stored template the restore does not install compiled against it, then one commit, one
fleet eviction and one transaction of the documents. The unit lands whole or not at all: a refusal is reported as
section errors naming everything refused, with nothing written. Nothing the archive lacks is deleted.

``overwrite`` writes every archived file and template; ``skip`` only the files and templates the target does not
hold. The archived templates are ``[]`` when the states feature is off; archived templates restored into a target
without it are refused by the feature's gate.

:func:`restored_jq_library` answers what the restore in progress leaves (the templates it writes and the library
it makes), so a check made before this section runs, such as the storage section's stored-text check, judges on
the store as the restore leaves it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.backup import BackupSectionReport
from tai42_contract.states.errors import StatesError
from tai42_contract.states.models import StateTemplateDocument
from tai42_kit.backup.payload import BackupPayloadVersionError, read_payload_version
from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_library import JqLibrary

from tai42_skeleton.backup.registry import current_import_mode, restored_view
from tai42_skeleton.jq_library import library_after
from tai42_skeleton.jq_library.backup import ArchivedLibraryFiles, export_files
from tai42_skeleton.states.backup import export_templates
from tai42_skeleton.states.template_install import templates_library_changes
from tai42_skeleton.template.errors import HolderUnreadableError, NoStorageProviderError, StoredObjectHeldError

_SECTION = "jq_library"
_VERSION = 2

# What a refused unit raises: a document or an attach the states service refuses (its feature gate included), the
# library refusing, no storage provider for a file, or a stored object holding a jq file the restore removes.
_REFUSALS = (StatesError, JqLibraryError, NoStorageProviderError, StoredObjectHeldError, HolderUnreadableError)

ArchivedTemplate = tuple[StateTemplateDocument, str | None]


async def export_jq_library() -> dict[str, Any]:
    """The section exporter: the uploaded library files and every state template with its jq file."""
    return {"version": _VERSION, "files": await export_files(), "templates": await export_templates()}


def _archived_templates(rows: object) -> tuple[list[ArchivedTemplate], list[str]]:
    """The archived ``templates`` rows as ``(document, jq)``, and one refusal line per row that does not read.

    A ``templates`` value that is not a list raises ``TypeError``.
    """
    if not isinstance(rows, list):
        raise TypeError("'templates' must be a list of {document, jq} objects")
    entries: list[ArchivedTemplate] = []
    refused: list[str] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or "jq" not in row or not (row["jq"] is None or isinstance(row["jq"], str)):
            refused.append(f"template row {index}: must be an object of 'document' and 'jq' (a string or null)")
            continue
        document = row.get("document")
        name = document.get("name") if isinstance(document, dict) else None
        try:
            entries.append((StateTemplateDocument.model_validate(document), row["jq"]))
        except ValidationError as exc:
            refused.append(f"template {name!r}: {exc}" if name is not None else f"template row {index}: {exc}")
    return entries, refused


def _read(payload: dict[str, Any]) -> tuple[bool, ArchivedLibraryFiles, list[ArchivedTemplate], list[str]]:
    """The payload as the import mode reads it: whether it overwrites, its files, its templates and its refused rows.

    A payload of another version, or of a malformed shape, raises.
    """
    read_payload_version(payload, supported=_VERSION, section=_SECTION)
    overwrite = current_import_mode() == "overwrite"
    files = ArchivedLibraryFiles(payload.get("files"), overwrite=overwrite)
    entries, refused = _archived_templates(payload.get("templates"))
    return overwrite, files, entries, refused


async def _landing(entries: list[ArchivedTemplate], *, overwrite: bool) -> tuple[list[ArchivedTemplate], set[str]]:
    """The archived templates the restore writes, and the names of the archived templates the target holds.

    ``overwrite`` writes every archived template; otherwise only the ones the target does not hold.
    """
    stored = {doc.name for doc, _jq in entries if await tai42_app.states.get_template(doc.name) is not None}
    return [(doc, jq) for doc, jq in entries if overwrite or doc.name not in stored], stored


@dataclass(frozen=True)
class RestoredJqLibrary:
    """What the ``jq_library`` restore in progress leaves: the templates it writes and the library it makes."""

    templates: dict[str, StateTemplateDocument]
    """Each template the restore writes, by name, taking the place of the stored one."""
    library: JqLibrary
    """The verified library of the stored files with the restore's files and template jq files in place."""


async def restored_jq_library() -> RestoredJqLibrary | None:
    """What the ``jq_library`` restore in progress leaves; ``None`` outside one, or when it leaves the store as is.

    Read as the importer reads its payload, against the store as the import found it: the templates the import
    mode writes, and the library :func:`~tai42_skeleton.jq_library.library_after` builds of the changes the
    importer's write makes. A payload the importer refuses whole, a unit whose library refuses and a unit no
    storage provider can store put nothing; the importer reports them.
    """
    return await restored_view(_SECTION, _restore_left)


async def _restore_left(payload: Any) -> RestoredJqLibrary | None:
    if not isinstance(payload, dict):
        return None
    try:
        overwrite, files, entries, refused = _read(payload)
    except (BackupPayloadVersionError, TypeError, ValueError):
        return None
    if refused:
        return None
    try:
        landing, _stored = await _landing(entries, overwrite=overwrite)
        library = await library_after(templates_library_changes(landing, files.changes))
    except _REFUSALS:
        return None
    return RestoredJqLibrary({doc.name: doc for doc, _jq in landing}, library)


def _tally(created: int, updated: int, skipped_existing: int) -> dict[str, int]:
    return {"created": created, "updated": updated, "skipped_existing": skipped_existing}


def _refused_report(errors: list[str], files: ArchivedLibraryFiles, templates: int) -> BackupSectionReport:
    return BackupSectionReport(
        skipped=len(files.files) + templates,
        errors=errors,
        details={"files": _tally(0, 0, 0), "templates": _tally(0, 0, 0)},
    )


async def import_jq_library(payload: dict[str, Any]) -> BackupSectionReport:
    """The section importer: the archived files and templates written as one checked library write.

    ``created``/``updated`` count the files and templates landed; ``details`` carries each kind's ``created``,
    ``updated`` and ``skipped_existing``. A refused unit reports its refusals as errors and every archived piece as
    skipped, with nothing written. A payload of any other version, or of a malformed shape, raises.
    """
    overwrite, files, entries, refused = _read(payload)
    if refused:
        return _refused_report(refused, files, len(entries) + len(refused))
    from tai42_skeleton.app import instance

    try:
        landing, stored = await _landing(entries, overwrite=overwrite)
        await instance.app.states.put_templates(landing, replace=overwrite, library_files=files.changes)
    except _REFUSALS as exc:
        return _refused_report([f"jq library: {exc}"], files, len(entries))
    files_tally = _tally(
        len(files.files) - len(files.stored),
        len(files.stored) if overwrite else 0,
        0 if overwrite else len(files.stored),
    )
    templates_tally = _tally(
        len(entries) - len(stored),
        len(stored) if overwrite else 0,
        0 if overwrite else len(stored),
    )
    return BackupSectionReport(
        created=files_tally["created"] + templates_tally["created"],
        updated=files_tally["updated"] + templates_tally["updated"],
        details={"files": files_tally, "templates": templates_tally},
    )


def register_jq_library_backup_section(registry: Any) -> None:
    """Register the ``jq_library`` section on ``registry``, after ``storage`` and before ``states``."""
    registry.register_section(_SECTION, export_jq_library, import_jq_library, secret=False)


__all__ = [
    "RestoredJqLibrary",
    "export_jq_library",
    "import_jq_library",
    "register_jq_library_backup_section",
    "restored_jq_library",
]
