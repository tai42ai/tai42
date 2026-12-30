"""Response models for the jq library operations."""

from __future__ import annotations

from pydantic import BaseModel, RootModel
from tai42_contract.app.responses import FanoutSummary
from tai42_contract.states.ownership import JqLibraryFileView


class JqLibraryFileList(RootModel[list[JqLibraryFileView]]):
    """The uploaded jq library files in the caller's reach."""


class JqLibraryFilesResult(BaseModel):
    """What a replace of the caller's jq library files changed, each file by its key."""

    written: list[str]
    """The keys whose text, or the copy it renders to, was new or changed."""
    deleted: list[str]
    """The keys stored before and absent from the new set."""
    kept: int
    """How many keys kept their stored text and copy."""
    fanout: FanoutSummary | None
    """The fleet eviction of the library; ``None`` when the set changed nothing."""
