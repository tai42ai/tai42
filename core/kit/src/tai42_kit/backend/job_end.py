"""What the end of a job's run carries across a queue beside its data: the type of a typed end, and a failed one.

A queue carries JSON data, and the platform reads a run's end by its type. So the few typed values a run hands back
(:data:`TYPED_ENDS`) cross as their data with the type's name beside it, never in it: no value a tool returns can pose
as one. A run that failed for whoever waits for it (:class:`~tai42_contract.interactions.RunTerminalFailed`) crosses as
the data of its failed end, stored with the failure of its job.
"""

from __future__ import annotations

from typing import Any, Final, get_args

from pydantic import BaseModel
from tai42_contract.interactions import ParkSignal, RunEnd, RunFailed, RunTerminalFailed

from tai42_kit.interactions.park_wait import failed_end, raised_failure

#: Each typed value a run hands back in place of plain data, by the name it crosses a queue under.
TYPED_ENDS: Final[dict[str, type[BaseModel]]] = {end.__name__: end for end in (*get_args(ParkSignal), RunEnd)}


def typed_end_name(value: Any) -> str | None:
    """The name ``value``'s type crosses a queue under; ``None`` for plain data."""
    name = type(value).__name__
    return name if TYPED_ENDS.get(name) is type(value) else None


def revived_end(name: str, data: Any) -> BaseModel:
    """The typed end that crossed as ``data`` under ``name``; a name no typed end has raises ``KeyError``."""
    return TYPED_ENDS[name].model_validate(data)


def stored_failure(failure: RunTerminalFailed) -> dict[str, Any]:
    """The JSON data a job's failure is stored with where its run raised ``failure``."""
    return failed_end(failure).model_dump(mode="json")


def revived_failure(data: Any) -> RunTerminalFailed:
    """The failure :func:`stored_failure` gave ``data`` of."""
    return raised_failure(RunFailed.model_validate(data))
