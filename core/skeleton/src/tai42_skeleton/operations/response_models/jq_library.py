"""Response models for the jq library operations."""

from __future__ import annotations

from pydantic import BaseModel
from tai42_contract.app.responses import FanoutSummary


class JqLibraryFilesResult(BaseModel):
    """What a replace of the uploaded jq library files changed, each file by its key."""

    written: list[str]
    """The keys whose text was new or changed."""
    deleted: list[str]
    """The keys stored before and absent from the new set."""
    kept: int
    """How many keys kept their stored text."""
    fanout: FanoutSummary | None
    """The fleet eviction of the library; ``None`` when the set changed nothing."""
