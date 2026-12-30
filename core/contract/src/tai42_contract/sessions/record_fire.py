"""A record's fire at a session or an agent target: what it hands over, and the input a session then holds for it."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from tai42_contract.sessions.inputs import SessionInput
from tai42_contract.sessions.record import SessionOrigin
from tai42_contract.states import StateBinding, StateContext


class RecordInputFire(BaseModel):
    """One fire of a record at a ``session`` or an ``agent`` target, handed over as one input of a session.

    ``target_name`` is the session's id or the template's name. ``origin`` is the stored record the fire is of and the
    fire's key: an ``agent`` target's session is the session map's entry under it; ``None`` for a fire that stores no
    record and takes no entry. ``input_id`` is the fire's own: a fire
    handed over again under it delivers the input it first delivered.
    ``built`` is what the record's start program built, ``None`` where the record sets none, and ``default_input``
    then is the input. ``state_binding`` runs its injections over the input under ``state_context``, the fire's;
    ``binding_owner`` is the owner of the record that holds it, ``None`` where the caller gave it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    target_kind: Literal["session", "agent"]
    target_name: str = Field(min_length=1)
    origin: SessionOrigin | None
    input_id: str = Field(min_length=1)
    default_input: SessionInput
    built: JsonValue | None = None
    state_binding: StateBinding | None = None
    binding_owner: str | None = None
    state_context: StateContext | None = None

    @model_validator(mode="after")
    def _binding_runs_under_the_fire_s_context(self) -> RecordInputFire:
        if self.state_binding is not None and self.state_context is None:
            raise ValueError("a state binding runs under the fire's state context; state_context is required with it")
        return self


class HandedInput(BaseModel):
    """The input a session holds for a fire, and the turn a holder of this worker started for it, else ``None``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str
    input_id: str
    turn: int | None


__all__ = ["HandedInput", "RecordInputFire"]
