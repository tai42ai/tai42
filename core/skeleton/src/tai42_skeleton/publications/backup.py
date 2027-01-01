"""The ``publication_settings`` backup section: each publication's settings row, by the publication's name."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from tai42_contract.backup import BackupSectionReport
from tai42_contract.publications import PublicationSettings
from tai42_contract.versioning.errors import DocumentNotFoundError
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.backup.registry import BackupMode, _empty_report
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.publications.settings_store import PublicationSettingsRow, publication_settings_store
from tai42_skeleton.publications.store import publication_store


class _SettingsEntry(PublicationSettings):
    """One entry of the section: the settings and the token of the version under test."""

    test_token: str | None = None

    def row(self) -> PublicationSettingsRow:
        settings = PublicationSettings.model_validate(self.model_dump(exclude={"test_token"}))
        return PublicationSettingsRow(settings, self.test_token)


class _EntryRefusedError(Exception):
    """An entry the restore does not write, with the reason."""


async def export_publication_settings() -> dict[str, dict[str, Any]]:
    """Every settings row that stands, keyed by its publication's name."""
    return {
        name: {**row.settings.model_dump(mode="json"), "test_token": row.test_token}
        for name, row in (await publication_settings_store().all()).items()
    }


async def import_publication_settings(payload: dict[str, Any], mode: BackupMode = "skip") -> BackupSectionReport:
    """Restore each publication's row: ``skip`` leaves one that stands, ``overwrite`` replaces it.

    An entry whose publication does not stand, whose token no version of it carries or whose domain is
    another publication's is one error naming the publication; the rest restore.
    """
    report = _empty_report()
    for name, fields in payload.items():
        try:
            await _restore_entry(report, name, fields, mode)
        except _EntryRefusedError as refused:
            report.errors.append(f"publication {name!r}: {refused}")
            report.skipped += 1
    return report


async def _restore_entry(report: BackupSectionReport, name: str, fields: Any, mode: BackupMode) -> None:
    row = _row_of(fields)
    store = publication_store()
    try:
        document_id = (await store.get(name)).document_id
    except DocumentNotFoundError as exc:
        raise _EntryRefusedError("no such publication") from exc
    unknown_token = row.test_token is not None and await store.version_by_preview(document_id, row.test_token) is None
    try:
        async with publication_settings_store().held(document_id) as held:
            stood = held.row != PublicationSettingsRow()
            if stood and mode == "skip":
                report.details["skipped_existing"] += 1
                return
            if unknown_token:
                raise _EntryRefusedError(f"none of its versions has the test token {row.test_token!r}")
            await held.put(row)
    except ConflictError as exc:
        raise _EntryRefusedError(exc.message) from exc
    if stood:
        report.updated += 1
    else:
        report.created += 1


def _row_of(fields: Any) -> PublicationSettingsRow:
    try:
        return _SettingsEntry.model_validate(fields).row()
    except ValidationError as exc:
        raise _EntryRefusedError(refusals_text(_SettingsEntry, exc, given=fields)) from exc


__all__ = ["export_publication_settings", "import_publication_settings"]
