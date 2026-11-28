"""Response models for the doors operations."""

from __future__ import annotations

from pydantic import BaseModel
from tai42_contract.doors import DoorDeclaration


class DoorListing(BaseModel):
    """Every declared door, sorted by name."""

    doors: list[DoorDeclaration]
