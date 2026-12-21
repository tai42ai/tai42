"""The end of a paused call as its own run's: shaped once by the stages that run was started through, and naming it.

A pause keeps its run's end record. The question whose answer drives a step may be another run's, and what that
question captured shapes that run's end alone.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.interactions import RunEnd, RunEndRecord, RunFailed, SuspendedInteraction
from tai42_kit.interactions.park_adoption import is_chained_park_key
from tai42_kit.interactions.park_index import Barrier


def _record_of(entry: Mapping[str, Any]) -> RunEndRecord:
    return RunEndRecord.model_validate(entry["end_record"])


def as_its_own_run(entry: Mapping[str, Any]) -> AbstractContextManager[None]:
    """Drive the run of ``entry`` inside: a question it asks keeps that run's stages."""
    return tai42_app.interactions.run_end_record_bound(_record_of(entry))


def _shaped_by_its_questions(entry: Mapping[str, Any], barrier: Barrier) -> bool:
    """Whether every answer that can drive the step is to a question of the call's own run, which shapes its end."""
    return (
        not barrier.waiters
        and entry["run_delivery_id"] == _record_of(entry).run_delivery_id
        and not any(is_chained_park_key(member) for member in barrier.expected)
    )


async def settled_end(entry: Mapping[str, Any], barrier: Barrier, end: Any) -> Any:
    """``end``, how the run of ``entry`` ended on the step of ``barrier``, as it is recorded.

    A call dispatched under a chain key is settled by that key, whoever waits for it. Any other is the outermost of its
    run: it is settled as that run and names it. It stays as it is where the platform settles it, every question of the
    step being that run's own and no other run waiting for it. A pause stands as it is.
    """
    if isinstance(end, SuspendedInteraction):
        return end
    dispatched_under = entry["dispatched_under"]
    if dispatched_under is None and _shaped_by_its_questions(entry, barrier):
        return end
    with as_its_own_run(entry):
        if dispatched_under is not None:
            return await tai42_app.interactions.settle_chained_terminal(dispatched_under, end)
        settled = await tai42_app.interactions.settle_run_end(end)
    run = _record_of(entry).run_delivery_id
    if isinstance(settled, RunFailed):
        return settled.model_copy(update={"run_delivery_id": run})
    return RunEnd(run_delivery_id=run, result=settled)


__all__ = ["as_its_own_run", "settled_end"]
