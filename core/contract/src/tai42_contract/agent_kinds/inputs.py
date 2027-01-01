"""``ResolvedInput`` — what a kind's ``turn`` receives.

The turn's number and its text and, at its first run, its files and the thread's lines the session has not seen.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from tai42_contract.interactions.models.media import MediaKind


class ResolvedAttachment(BaseModel):
    """One attachment: its file under ``/workspace/.inbox/<turn>/``, its media type, the platform's kind of it.

    ``converted`` is the file's conversion result, placed as an attachment of its own; ``conversion_error`` says why
    the file could not be converted. Both are ``None`` on a file no conversion was asked for.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str = Field(min_length=1)
    media_type: str = Field(min_length=1)
    kind: MediaKind
    converted: ResolvedAttachment | None = None
    conversion_error: str | None = None


#: Who said a thread line: the participant (``user``) or a line the participant read (``assistant``).
MemoryRole = Literal["user", "assistant"]


class UnseenLine(BaseModel):
    """One line of the conversation thread a session neither wrote nor was handed: who said it, its text, its files.

    A line's ``attachments`` are placed in the turn's inbox directory as the input's are.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: MemoryRole
    content: str
    attachments: list[ResolvedAttachment] = Field(default_factory=list[ResolvedAttachment])


class ResolvedInput(BaseModel):
    """An input's turn: its number and its text, with its attachments as files at the turn's first run.

    ``unseen`` holds, oldest first, the lines of the conversation thread the input came from that the session has not
    seen since its last turn there; the kind places them in its engine's conversation before the input. A turn taken up
    after a lost holder (``attach`` reported ``mid_turn``) carries its text as recorded, no attachment and no unseen
    line: its files and those lines were placed at its first run, and the kind sends a taken-up input nothing again.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    turn: int = Field(ge=1)
    text: str | None = None
    attachments: list[ResolvedAttachment] = Field(default_factory=list[ResolvedAttachment])
    unseen: list[UnseenLine] = Field(default_factory=list[UnseenLine])


__all__ = ["MemoryRole", "ResolvedAttachment", "ResolvedInput", "UnseenLine"]
