"""The one input shape every door that delivers an input to a session builds."""

from __future__ import annotations

from collections.abc import Collection
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

#: A media id the media ingest chokepoint minted: an image or a document.
MediaRef = Annotated[str, Field(min_length=1)]

#: The refusal of an input :func:`input_is_empty` finds empty.
EMPTY_INPUT_REFUSAL = "empty input"


def input_is_empty(text: str | None, attachments: Collection[object]) -> bool:
    """Whether an input of ``text`` and ``attachments`` carries neither; an empty text is none."""
    return not text and not attachments


class SessionInput(BaseModel):
    """One input: its text and its attachments; the input seam refuses one that carries neither."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str | None = None
    attachments: list[MediaRef] = Field(default_factory=list[MediaRef])

    @property
    def is_empty(self) -> bool:
        """Whether the input carries neither a text nor an attachment."""
        return input_is_empty(self.text, self.attachments)


__all__ = ["EMPTY_INPUT_REFUSAL", "MediaRef", "SessionInput", "input_is_empty"]
