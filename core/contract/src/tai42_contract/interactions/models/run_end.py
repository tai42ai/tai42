"""How a run that waited on another run's question ends: the record it is settled by and the end it hands back.

The platform shapes the end of the run whose question was answered by what that question captured. A drive may end
another run instead, one that waited for it; that run's end is shaped by its own :class:`RunEndRecord` and returned
as a :class:`RunEnd`.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator

from tai42_contract.interactions.models.response import ParkSignal, RunFailed
from tai42_contract.preset_stages import PresetParkStages


class RunEndRecord(BaseModel):
    """What the platform needs to settle a parked run's end; its driver stores it and gives it back unread.

    ``run_delivery_id`` is the run's delivery identity, one for its whole life, or ``None`` for a run started outside
    any. ``nested`` says that another run started this one: its end goes back to that run where it waits for it, and
    is delivered under this run's own id where nobody does. ``stages`` are the output stages of the preset dispatches
    the run was started through.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_delivery_id: str | None
    nested: bool
    stages: PresetParkStages


class RunEnd(BaseModel):
    """The end of the run with this id, settled whole: its own output stages and state updates already applied.

    A resume or a give-up handler that ends a run other than the one whose question it was driven for returns that
    run's end as this: the platform takes ``result`` as it is, applies no output stage and no state update to it, and
    delivers it out of band under ``run_delivery_id``, a nested run's under the id of its own, so that it and the end of
    the run that started it are both delivered. ``None`` delivers it as the end of the question's run. ``result`` is
    the output of a run that ended well; a failed run is a :class:`~tai42_contract.interactions.RunFailed`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_delivery_id: str | None
    result: Any

    @field_validator("result")
    @classmethod
    def _ended_well(cls, result: Any) -> Any:
        if isinstance(result, RunFailed | ParkSignal):
            kind = type(result).__name__
            raise ValueError(f"a run end holds the output of a run that ended well, not a {kind}")  # noqa: TRY004 - a field validator refusing two classes: only a ValueError becomes a ValidationError
        return result
