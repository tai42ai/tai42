"""The history of the migrations that rewrote a state's stored documents."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict

from tai42_contract.states.models import StateDoor


class StateMigrationEntry(BaseModel):
    """One applied migration of a state.

    The declaration versions it moved the state between, its jq ``program``, how many ``records`` it
    rewrote, when it was applied, and the ``door`` and ``actor`` that asked for it. ``template`` and
    ``path`` name the attachment whose attach, detach or template replace carried the program; both are
    ``None`` for a re-declare.
    """

    model_config = ConfigDict(extra="forbid")

    from_version: int
    to_version: int
    program: str
    records: int
    applied_at: datetime
    door: StateDoor
    actor: str | None = None
    template: str | None = None
    path: list[str] | None = None
