"""``ResolvedInput`` — what a kind's ``turn`` receives: the turn's number, text, and attachments as inbox files."""

from __future__ import annotations

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tai42_contract.interactions.models.media import MediaKind


class ResolvedAttachment(BaseModel):
    """One attachment: its file under ``/workspace/.inbox/<turn>/``, its media type, the platform's kind of it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str = Field(min_length=1)
    media_type: str = Field(min_length=1)
    kind: MediaKind


class ResolvedInput(BaseModel):
    """An input's turn, its text and its attachments as files; at least one of text and attachments is present.

    ``turn`` is the number of the turn the input started.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    turn: int = Field(ge=1)
    text: str | None = None
    attachments: list[ResolvedAttachment] = Field(default_factory=list[ResolvedAttachment])

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if self.text is None and not self.attachments:
            raise ValueError("a resolved input carries text or attachments")
        return self


__all__ = ["ResolvedAttachment", "ResolvedInput"]
