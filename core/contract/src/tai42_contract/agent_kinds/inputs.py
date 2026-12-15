"""``ResolvedInput`` — what a kind's ``turn`` receives: the turn's number, at its first run its text and files."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from tai42_contract.interactions.models.media import MediaKind


class ResolvedAttachment(BaseModel):
    """One attachment: its file under ``/workspace/.inbox/<turn>/``, its media type, the platform's kind of it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str = Field(min_length=1)
    media_type: str = Field(min_length=1)
    kind: MediaKind


class ResolvedInput(BaseModel):
    """An input's turn: its number, with its text and its attachments as files at the turn's first run.

    A turn taken up after a lost holder (``attach`` reported ``mid_turn``) carries its number alone: its content was
    handed at its first run and the engine has it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    turn: int = Field(ge=1)
    text: str | None = None
    attachments: list[ResolvedAttachment] = Field(default_factory=list[ResolvedAttachment])


__all__ = ["ResolvedAttachment", "ResolvedInput"]
