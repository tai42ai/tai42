"""The handing of a record's message to the session that took it, recorded right before that session's turn runs."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, JsonValue
from tai42_contract.states import StateBinding

from tai42_skeleton.conversations.models import MemoryAppended, TurnTarget


class HandedBinding(BaseModel):
    """The route's state binding a session's turn runs under: the binding, the input its injections left, the door."""

    model_config = ConfigDict(frozen=True)

    binding: StateBinding
    run_input: dict[str, JsonValue]
    door_id: str


class TurnHanding(BaseModel):
    """The handing of a record's message to ``target``, the session that took it.

    ``unseen_pending`` and ``memory_appended`` are what the turn's unseen read left pending and handed; ``binding`` is
    the route's state binding the turn runs under, ``None`` on a route that carries none.
    """

    model_config = ConfigDict(frozen=True)

    target: TurnTarget
    unseen_pending: list[str]
    memory_appended: MemoryAppended | None
    binding: HandedBinding | None


__all__ = ["HandedBinding", "TurnHanding"]
