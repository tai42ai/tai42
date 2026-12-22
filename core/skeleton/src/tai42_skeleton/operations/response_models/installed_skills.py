"""Response models for the installed skills listing."""

from __future__ import annotations

from pydantic import RootModel
from tai42_contract.manifest import SkillEntry


class InstalledSkillListing(RootModel[list[SkillEntry]]):
    """Every installed skill as the manifest's ``skills`` section lists it."""
