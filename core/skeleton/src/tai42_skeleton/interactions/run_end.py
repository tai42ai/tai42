"""Whose end a platform drive holds, and how each run's end is shaped once.

A drive answers one run's question and may end another run that waited on it. The question's captured output stages and
deferred state binding belong to the run that asked; a run the driver names by its end record is settled by that record.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, NamedTuple
from uuid import uuid4

from tai42_contract.interactions import (
    DeferredBinding,
    RunEnd,
    RunEndRecord,
    RunFailed,
    RunTerminalFailed,
    current_deferred_binding,
    current_run_face,
    deferred_binding_scope,
    outer_run_face,
)
from tai42_contract.presets import PresetParkStages
from tai42_contract.tools import get_run_delivery_id

from tai42_skeleton.interactions.delivery_ladder import is_nonterminal
from tai42_skeleton.interactions.park_lineage import park_chain_keys
from tai42_skeleton.interactions.run_completion import apply_deferred_binding
from tai42_skeleton.tools.stage_frames import (
    capture_park_stages,
    current_drive_output_stages,
    drive_output_stages,
    settle_by_stages,
    stages_dispatched_under,
)

__all__ = ["answering_run", "capture_run_end_record", "run_end_record_bound", "settle_run_end", "take_run_end"]


@dataclass(frozen=True)
class _DrivenRun:
    """The run a drive works on: the one of ``bound``, the record its driver bound, else the question's.

    ``bound_in`` is the run face the record was bound in, the face of whoever drives the run: the face the run opens
    in it is the run's own.
    """

    bound: RunEndRecord | None = None
    bound_in: object | None = None


_driven_run: ContextVar[_DrivenRun | None] = ContextVar("tai42_driven_run", default=None)


@contextmanager
def answering_run() -> Iterator[None]:
    """Work on the run whose question is answered or given up on, for the span of the drive."""
    token = _driven_run.set(_DrivenRun())
    try:
        yield
    finally:
        _driven_run.reset(token)


def _own_id() -> str | None:
    """The id of a run with no record bound: that of the run the state binding in force belongs to, else that in force.

    The id in force is another run's where a caller took the run over; the binding in force is never the caller's.
    """
    deferred = current_deferred_binding()
    if deferred is not None:
        return deferred.run_delivery_id
    return get_run_delivery_id()


def capture_run_end_record() -> RunEndRecord:
    """The end record of the run in force, over the stages a park raised here records.

    It keeps the chained calls such a park names and those of the record bound for the run, which a question of
    another run does not name.

    A run keeps one id for life, whoever drives it: that of the record bound for it, else that of the run the deferred
    state binding in force belongs to, else the id in force. A question it asks is stored under the id in force, the
    caller's where a caller took the run over.

    A run opened in another run's face and not resumed there is nested: its record names an id of its own, under
    which its end is delivered where the run that started it does not wait for it, and keeps the stages of the preset
    dispatches that run made around it. A run whose record is bound is nested where that record says so, and any other
    is not: a resumed run whose face was opened in that of the run answering it is not nested in that run.
    """
    driven = _driven_run.get() or _DrivenRun()
    outer_face = outer_run_face()
    if outer_face is not None and outer_face is not driven.bound_in:
        return RunEndRecord(
            run_delivery_id=str(uuid4()),
            nested=True,
            stages=PresetParkStages(terminal=stages_dispatched_under(outer_face)),
        )
    bound = driven.bound
    chain_keys = (*park_chain_keys(), *(() if bound is None else bound.stages.chained))
    return RunEndRecord(
        run_delivery_id=_own_id() if bound is None else bound.run_delivery_id,
        nested=bound is not None and bound.nested,
        stages=capture_park_stages(chain_keys) or PresetParkStages(),
    )


@contextmanager
def run_end_record_bound(record: RunEndRecord) -> Iterator[None]:
    """Drive the run of ``record`` inside: what it asks keeps its stages, and its end settles by them.

    A deferred state binding in force that names another run is not its own and is withheld; so is any where no question
    is driven, as when a teardown ends the run this one waited on.
    """
    deferred = current_deferred_binding() if _driven_run.get() is not None else None
    names_the_run = deferred is not None and deferred.run_delivery_id == record.run_delivery_id
    token = _driven_run.set(_DrivenRun(record, current_run_face()))
    try:
        with deferred_binding_scope(deferred if names_the_run else None), drive_output_stages(record.stages):
            yield
    finally:
        _driven_run.reset(token)


async def settle_run_end(result: Any) -> Any:
    """``result``, the end of the run in force, with its terminal stages applied, then its deferred state updates.

    The end is then settled whole: handed back as a ``RunEnd``, nothing of it is applied again.

    A refusal settles to a ``RunFailed`` naming the preset, with no update. A ``RunFailed`` and a pause pass through,
    and so does every result with no question driven and no record bound, where the door still holds the run.
    """
    if _driven_run.get() is None or is_nonterminal(result):
        return result
    stages = current_drive_output_stages()
    settled = result if stages is None else await settle_by_stages(stages.terminal, result)
    if not isinstance(settled, RunFailed):
        await apply_deferred_binding(current_deferred_binding(), settled)
    return settled


class TakenEnd(NamedTuple):
    """What a drive ended with: the plain ``result``, the run it is the end of, the state binding that applies to it."""

    result: Any
    run_delivery_id: str | None
    deferred_binding: DeferredBinding | None


async def take_run_end(
    result: Any,
    *,
    run_delivery_id: str | None,
    stages: PresetParkStages | None,
    deferred_binding: DeferredBinding | None,
) -> TakenEnd:
    """The plain value a drive of ``run_delivery_id``'s question ended with, whose end it is and what applies to it.

    A bare ``result`` is that run's own end: ``stages``' terminal stages shape it, a refusal raising the run's
    :class:`RunTerminalFailed`, and ``deferred_binding`` applies. A ``RunEnd`` is settled whole, its run's stages and
    state updates applied (:func:`settle_run_end`), and neither applies again; the run it names, the question's where it
    names none, is the one it is delivered as. A ``RunFailed`` is the failure of the run it names, read the same way. A
    re-park passes through.
    """
    if isinstance(result, RunEnd):
        return TakenEnd(result.result, result.run_delivery_id or run_delivery_id, None)
    if isinstance(result, RunFailed):
        return TakenEnd(result, result.run_delivery_id or run_delivery_id, None)
    if stages is None or is_nonterminal(result):
        return TakenEnd(result, run_delivery_id, deferred_binding)
    shaped = await settle_by_stages(stages.terminal, result)
    if isinstance(shaped, RunFailed):
        raise RunTerminalFailed(shaped.outcome)
    return TakenEnd(shaped, run_delivery_id, deferred_binding)
