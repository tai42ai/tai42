"""The state binding of a door whose run paused, as the question keeps it until that run ends."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict

from tai42_contract.states import SettledAttach


class DeferredBinding(BaseModel):
    """A door's state binding and what its updates read, carried to the end of the run they are evaluated over.

    ``attaches`` are those of the door's binding merged with the dispatched preset's, as they were settled where the run
    started. ``run_input`` is the input the binding saw, its injections made: the updates read it as ``$input``. Both
    may hold person data, and leave with the question a person erase tears down. ``door_id`` is the dispatched
    definition the updates write as. ``run_delivery_id`` is the delivery identity of the run the door started: the
    updates read that run's end alone and are keyed on it, so a repeated delivery applies them once. It is not the
    question's own identity where another run answered the run's earlier question.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    attaches: list[SettledAttach]
    run_input: dict[str, Any]
    door_id: str
    run_delivery_id: str
