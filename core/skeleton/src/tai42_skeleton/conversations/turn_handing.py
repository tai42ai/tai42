"""The handing of a record's message to its target, recorded right before the target is handed the turn."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from tai42_skeleton.conversations.models import MemoryAppended, TurnTarget


class TurnHanding(BaseModel):
    """The handing of a record's message to ``target``: the session that took it, or the model-call tool it runs.

    ``unseen_pending`` and ``memory_appended`` are what the turn's unseen read left pending and handed.
    """

    model_config = ConfigDict(frozen=True)

    target: TurnTarget
    unseen_pending: list[str]
    memory_appended: MemoryAppended | None


__all__ = ["TurnHanding"]
