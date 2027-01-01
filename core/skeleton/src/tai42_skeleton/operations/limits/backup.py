"""The ``person_limits`` backup section: each person's override of the per-person settings, by the person's key."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from tai42_contract.backup import BackupSectionReport
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.backup.registry import BackupMode, _empty_report
from tai42_skeleton.operations.limits.store import PersonLimitsOverride, person_limits_store


async def export_person_limits() -> dict[str, dict[str, Any]]:
    """Every person's override, its unset fields absent, keyed by the person (a member id or a human principal's id)."""
    return {
        person: override.model_dump(mode="json", exclude_none=True)
        for person, override in (await person_limits_store().all_overrides()).items()
    }


async def import_person_limits(payload: dict[str, Any], mode: BackupMode = "skip") -> BackupSectionReport:
    """Restore each person's override under its lock: ``skip`` leaves one that stands, ``overwrite`` replaces it.

    A row that is no override is one error naming the person; the rest restore. The person need not exist
    yet: a member restores with the accounts provider's section, and the override is read once they do.
    """
    report = _empty_report()
    store = person_limits_store()
    for person, fields in payload.items():
        try:
            override = PersonLimitsOverride.model_validate(fields)
        except ValidationError as exc:
            report.errors.append(f"person {person!r}: {refusals_text(PersonLimitsOverride, exc)}")
            report.skipped += 1
            continue
        async with store.held(person) as held:
            stood = held.override != PersonLimitsOverride()
            if stood and mode == "skip":
                report.details["skipped_existing"] += 1
                continue
            await held.put(override)
        if stood:
            report.updated += 1
        else:
            report.created += 1
    return report


__all__ = ["export_person_limits", "import_person_limits"]
