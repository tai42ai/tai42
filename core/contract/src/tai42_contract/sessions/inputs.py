"""The one input shape every door that delivers an input to a session builds."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

#: A media id the media ingest chokepoint minted: an image or a document.
MediaRef = Annotated[str, Field(min_length=1)]


class SessionInput(BaseModel):
    """One input: its text and its attachments; the input seam refuses one that carries neither."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str | None = None
    attachments: list[MediaRef] = Field(default_factory=list[MediaRef])

    @property
    def is_empty(self) -> bool:
        """Whether the input carries no text and no attachment; an empty text is none."""
        return not self.text and not self.attachments


__all__ = ["MediaRef", "SessionInput"]
