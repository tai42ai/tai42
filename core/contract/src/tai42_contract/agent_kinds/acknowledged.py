"""``Acknowledged`` — what the log holds of an engine's frames, handed to a reattaching kind."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class AcknowledgedTurn(BaseModel):
    """The turn the log holds open: its number, and the ``frame_id`` of an engine-originated turn's start."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    turn: int = Field(ge=1)
    frame_id: str | None


class AcknowledgedAsk(BaseModel):
    """An ask the kind raised that its engine may still wait on: the frame it raised it in and its turn."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ask_id: str
    frame_id: str
    turn: int = Field(ge=1)
    work_id: str | None = None


class Acknowledged(BaseModel):
    """The newest ``frame_id`` the log holds, the turn it holds open and the pending asks; ``None`` where none."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    frame_id: str | None
    turn: AcknowledgedTurn | None
    asks: list[AcknowledgedAsk] = Field(default_factory=list[AcknowledgedAsk])


__all__ = ["Acknowledged", "AcknowledgedAsk", "AcknowledgedTurn"]
