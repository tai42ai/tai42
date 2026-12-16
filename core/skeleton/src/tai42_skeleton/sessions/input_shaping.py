"""The shaped input: what an input's turn is handed, ``{text, attachments, unseen}``, every file a media id."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.agent_kinds import MemoryRole
from tai42_contract.sessions import MediaRef


class ShapedLine(BaseModel):
    """One thread line the turn is handed before its input: who said it, its text, its files by their media ids."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: MemoryRole
    content: str
    attachments: list[MediaRef] = Field(default_factory=list[MediaRef])


class ShapedInput(BaseModel):
    """The input a turn is handed: its text, its files by their media ids, and the lines handed before it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str | None = None
    attachments: list[MediaRef] = Field(default_factory=list[MediaRef])
    unseen: list[ShapedLine] = Field(default_factory=list[ShapedLine])


__all__ = ["ShapedInput", "ShapedLine"]
