"""``GET /api/skills`` — the installed skills, read in process from the live manifest."""

from __future__ import annotations

from typing import Any

from tai42_skeleton.marketplace.installed_skills import installed_skills
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.response_models.installed_skills import InstalledSkillListing


@operation(summary="List the installed skills", tags=["agents"], response_model=InstalledSkillListing)
async def list_skills() -> list[dict[str, Any]]:
    """Every installed skill an agent template may name, each with its version and description."""
    return [entry.model_dump() for entry in installed_skills()]


__all__ = ["list_skills"]
