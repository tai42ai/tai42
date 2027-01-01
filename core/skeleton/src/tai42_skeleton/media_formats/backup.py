"""The ``media_formats`` backup section: the conversions for everyone and each principal's own with its owner."""

from __future__ import annotations

from collections import Counter
from typing import Any

from pydantic import ValidationError
from tai42_contract.backup import BackupSectionReport
from tai42_contract.media_formats import MediaConversionRecord
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.backup.registry import BackupMode, _empty_report
from tai42_skeleton.media_formats.store import every_conversion, restore_conversions


async def export_media_formats() -> list[dict[str, Any]]:
    """Every conversion of every list, those for everyone first, their ``owner`` null."""
    return [conversion.model_dump(mode="json") for conversion in await every_conversion()]


async def import_media_formats(payload: list[Any], mode: BackupMode = "skip") -> BackupSectionReport:
    """Restore the conversions, each into its owner's list, in one transaction; none is removed.

    A conversion is known by its list, its pair and its tool: ``skip`` leaves one that stands,
    ``overwrite`` writes the backup's over it. A pair's default goes the same way in each list, and a pair
    with none there takes the backup's under both. A row that is no conversion is reported by its place in
    the backup, counted from 1, and the rest are restored. The owner need not exist yet: a member restores
    with the accounts provider's section.
    """
    report = _empty_report()
    conversions: list[MediaConversionRecord] = []
    for place, given in enumerate(payload, start=1):
        try:
            conversions.append(MediaConversionRecord.model_validate(given))
        except ValidationError as exc:
            report.errors.append(f"conversion {place}: {refusals_text(MediaConversionRecord, exc)}")
            report.skipped += 1
    outcomes = Counter(await restore_conversions(conversions, overwrite=mode == "overwrite"))
    report.created = outcomes["created"]
    report.updated = outcomes["updated"]
    report.details["skipped_existing"] = outcomes["skipped_existing"]
    return report


__all__ = ["export_media_formats", "import_media_formats"]
