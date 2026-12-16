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
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.backup import BackupSectionReport
from tai42_contract.states.errors import StatesError
from tai42_contract.states.models import StateTemplateDocument
from tai42_kit.backup.payload import read_payload_version
from tai42_kit.utils.data.jq_errors import JqLibraryError

from tai42_skeleton.backup.registry import current_import_mode
from tai42_skeleton.jq_library import NoLibraryStoreError
from tai42_skeleton.jq_library.backup import ArchivedLibraryFiles, export_files
from tai42_skeleton.states.backup import export_templates
from tai42_skeleton.template.errors import HolderUnreadableError, StoredObjectHeldError

_SECTION = "jq_library"
_VERSION = 2

# What a refused unit raises: a document or an attach the states service refuses (its feature gate included), the
# library refusing, no storage provider for a file, or a stored object holding a jq file the restore removes.
_REFUSALS = (StatesError, JqLibraryError, NoLibraryStoreError, StoredObjectHeldError, HolderUnreadableError)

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
    read_payload_version(payload, supported=_VERSION, section=_SECTION)
    overwrite = current_import_mode() == "overwrite"
    files = ArchivedLibraryFiles(payload.get("files"), overwrite=overwrite)
    entries, refused = _archived_templates(payload.get("templates"))
    if refused:
        return _refused_report(refused, files, len(entries) + len(refused))
    from tai42_skeleton.app import instance

    try:
        stored = {doc.name for doc, _jq in entries if await tai42_app.states.get_template(doc.name) is not None}
        landing = [(doc, jq) for doc, jq in entries if overwrite or doc.name not in stored]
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


__all__ = ["export_jq_library", "import_jq_library", "register_jq_library_backup_section"]
