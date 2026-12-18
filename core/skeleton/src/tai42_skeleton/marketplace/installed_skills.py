"""The installed skills: the entries of the live manifest's ``skills`` section, which the installer alone writes."""

from __future__ import annotations

from tai42_contract.manifest import SkillEntry

from tai42_skeleton.app import instance


def installed_skills() -> tuple[SkillEntry, ...]:
    """The live manifest's entry of every installed skill, in the manifest's order."""
    return tuple(instance.app.admin.live_manifest_typed.skills)


def installed_skill(name: str) -> SkillEntry | None:
    """The live manifest's entry of the installed skill ``name``, or ``None`` where no entry names it."""
    return next((entry for entry in installed_skills() if entry.name == name), None)


__all__ = ["installed_skill", "installed_skills"]
