"""The ``sandbox_profiles`` backup section: every profile's record, the deployment's default among them.

A row restores as the backup holds it, but for its two dates, which the store sets: one whose limits the
deployment's sandbox provider cannot make is written like any other.
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from tai42_contract.backend import ScheduleImportMode
from tai42_contract.backup import BackupSectionReport
from tai42_contract.sandbox_profiles import SandboxProfile
from tai42_kit.backup.report import section_report
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.sandbox_profiles.store import create_profile, list_profiles, replace_profile


async def export_sandbox_profiles() -> dict[str, Any]:
    """Every sandbox profile, a private one among them."""
    return {"profiles": [profile.model_dump(mode="json") for profile in await list_profiles()]}


async def import_sandbox_profiles(payload: dict[str, Any], mode: ScheduleImportMode = "skip") -> BackupSectionReport:
    """Restore each profile by its name: ``skip`` keeps the one that stands, ``overwrite`` writes the backup's over it.

    A row that is no profile is reported and the rest are restored.
    """
    rows = payload.get("profiles")
    if not isinstance(rows, list):
        raise ValueError("the sandbox_profiles section must hold 'profiles' as a list")  # noqa: TRY004 - a restore reports a section it cannot read by its ValueError
    report = section_report(BackupSectionReport(details={"skipped_existing": 0}))
    for given in rows:
        try:
            profile = SandboxProfile.model_validate(given)
        except ValidationError as exc:
            name = given.get("name") if isinstance(given, dict) else None
            report.errors.append(f"sandbox profile {name!r}: {refusals_text(SandboxProfile, exc)}")
            report.skipped += 1
            continue
        if await create_profile(profile) is not None:
            report.created += 1
        elif mode == "skip":
            report.details["skipped_existing"] += 1
        else:
            await replace_profile(profile)
            report.updated += 1
    return report


__all__ = ["export_sandbox_profiles", "import_sandbox_profiles"]
