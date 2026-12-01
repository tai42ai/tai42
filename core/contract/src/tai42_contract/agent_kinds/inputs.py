"""``ResolvedInput`` — what a kind's ``turn`` receives: the text, and the attachments as files in the turn's inbox."""

from __future__ import annotations

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ResolvedAttachment(BaseModel):
    """One attachment as a file under ``/workspace/.inbox/<turn>/`` and its media type."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str = Field(min_length=1)
    media_type: str = Field(min_length=1)


class ResolvedInput(BaseModel):
    """An input's text and its attachments as files; at least one of the two is present."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str | None = None
    attachments: list[ResolvedAttachment] = Field(default_factory=list[ResolvedAttachment])

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if self.text is None and not self.attachments:
            raise ValueError("a resolved input carries text or attachments")
        return self


__all__ = ["ResolvedAttachment", "ResolvedInput"]
