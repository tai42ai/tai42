"""The worker's seam: every dequeued job's tool run passes through :func:`backend_fire`, once.

A job's door signals ride it under the reserved job kwargs (:mod:`tai42_kit.utils.schedule_subject`)
and are popped into :class:`JobSignals` before the run. :func:`backend_fire` binds the identity the
job carries, once, through the interactions facade, as the job's door:

* a schedule's job carries the schedule door's signal, the schedule's name, and its target's kind, and is
  fired through the schedule door (:func:`~tai42_kit.backend.schedule_fire.fire_schedule_door` for a ``tool``
  target, :func:`~tai42_kit.backend.schedule_fire.fire_schedule_input` for a ``session`` or an ``agent``), bound to the
  schedule's ``runs_as`` pair, the key one of the schedule's owner's, and asked of the one
  ownership check as a use; a refused bind or use is recorded as the schedule's row error on the
  backend's schedule store (:func:`register_schedule_fire_store`), and a fire that binds clears it;
* every other job — a background task's, and the callback after it — is the ``continuation`` door's
  run, bound to the identity its submitter had bound, under the state context its submitter had
  deposited (:func:`job_frame`); a job carrying a context is driven receiver-less through ``visit``
  (a park stays subject-tracked), one carrying none goes straight to ``run_tool``. The callback job
  opens the frame itself, before it renders, and fires its tool inside it (:func:`fire_in_job_frame`).

Homed in kit's backend package so a backend plugin reaches it without importing the skeleton.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from tai42_contract.app import tai42_app
from tai42_contract.backend.scheduling import SCHEDULE_KIND, ScheduleRowError
from tai42_contract.ownership import OwnershipAct, RecordOutOfReachError

from tai42_kit.backend.schedule_fire import SCHEDULE_FEATURE, fire_schedule_door, fire_schedule_input
from tai42_kit.backend.schedule_writes import owned_schedule
from tai42_kit.utils.schedule_subject import (
    pop_forwarded_state_context,
    pop_schedule_contract,
    pop_schedule_door,
    pop_schedule_execution_identity,
    pop_schedule_input,
    pop_schedule_state_binding,
    pop_schedule_subject,
    pop_schedule_target_kind,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from tai42_contract.backend.schedule_store import ScheduleStore
    from tai42_contract.conversation_target import ConversationTargetKind
    from tai42_contract.interactions import VisitOutcome
    from tai42_contract.interactions.door_contract import ParkableDoorMixin
    from tai42_contract.sessions import SessionInput
    from tai42_contract.states import StateBinding, StateContext, StateSubject


@dataclass(frozen=True)
class JobSignals:
    """The door signals one dequeued job carries.

    ``schedule`` is the schedule door's signal, the name of the schedule the job fires, ``None`` on a
    job that fires none; ``target_kind``, ``schedule_input``, ``subject``, ``state_binding`` and ``contract`` ride a
    schedule's job alone (its input a ``session`` or ``agent`` target's),
    ``context`` a task's or a callback's job alone. ``runs_as`` and ``fingerprint`` are the identity
    the job binds, both ``None`` when it carries none.
    """

    schedule: str | None
    target_kind: ConversationTargetKind | None
    schedule_input: SessionInput | None
    runs_as: str | None
    fingerprint: str | None
    subject: StateSubject | None
    state_binding: StateBinding | None
    contract: ParkableDoorMixin | None
    context: StateContext | None


def pop_job_signals(kwargs: dict[str, Any]) -> JobSignals:
    """Strip every reserved door kwarg from ``kwargs`` into the job's :class:`JobSignals`.

    Mutates ``kwargs`` in place so no reserved kwarg reaches the tool. A schedule's signal beside a
    forwarded context, or a schedule-only signal on a job without the schedule's signal, is a corrupt
    job and raises ``TypeError``.
    """
    identity = pop_schedule_execution_identity(kwargs)
    runs_as, fingerprint = identity if identity is not None else (None, None)
    signals = JobSignals(
        schedule=pop_schedule_door(kwargs),
        target_kind=pop_schedule_target_kind(kwargs),
        schedule_input=pop_schedule_input(kwargs),
        runs_as=runs_as,
        fingerprint=fingerprint,
        subject=pop_schedule_subject(kwargs),
        state_binding=pop_schedule_state_binding(kwargs),
        contract=pop_schedule_contract(kwargs),
        context=pop_forwarded_state_context(kwargs),
    )
    if signals.schedule is not None and signals.context is not None:
        raise TypeError("a schedule's job carries a forwarded state context; only a task's job carries one")
    if signals.schedule is None and (
        signals.subject is not None
        or signals.state_binding is not None
        or signals.contract is not None
        or signals.target_kind is not None
        or signals.schedule_input is not None
    ):
        raise TypeError(
            "a job without the schedule door's signal carries a schedule's subject, binding, contract, target or input"
        )
    if signals.schedule is not None and signals.target_kind is None:
        raise TypeError("a schedule's job carries no target kind")
    return signals


async def backend_fire(tool_name: str, arguments: Any, signals: JobSignals, *, job_id: str) -> Any:
    """Run ``tool_name`` with ``arguments`` as the job ``signals`` describe, under the job's one bind.

    ``arguments`` are the tool's alone and are never read for a signal. ``job_id`` is the backend's id
    of the job being run; a schedule's fire at a session or an agent delivers its input under it, so a
    job run again delivers the input it delivered. Returns the run's result, the
    re-park sentinel of a run that parked, or ``None`` for a schedule's run that started nothing. The
    bind's refusal, or the frame's internal error for a task's job carrying no identity, propagates
    with the body never entered: the job fails, its tool not run; a
    schedule's refusal is first recorded as the schedule's row error, which a fire that binds clears.
    The job body (:func:`~tai42_kit.backend.job_run.run_dispatched_tool`, or the callback job's) wraps
    this call in the dispatched-job scope.
    """
    if signals.schedule is not None:
        return await _fire_schedule(tool_name, arguments, signals, signals.schedule, job_id)

    async with job_frame(signals):
        return await fire_in_job_frame(tool_name, arguments, signals)


def job_frame(signals: JobSignals) -> AbstractAsyncContextManager[Any]:
    """The bind of a task's job: its carried identity as the ``continuation`` door, its carried context deposited."""
    return tai42_app.interactions.continuation_job_frame(signals.runs_as, signals.fingerprint, signals.context)


async def fire_in_job_frame(tool_name: str, arguments: Any, signals: JobSignals) -> Any:
    """Run ``tool_name`` with ``arguments`` inside the task job's open :func:`job_frame`."""
    if signals.context is None:
        return await tai42_app.tools.run_tool(tool_name, arguments, offload_sync=True)

    async def _start(extras: Mapping[str, Any]) -> Any:
        return await tai42_app.tools.run_tool(tool_name, arguments, offload_sync=True, extras=extras)

    outcome = await tai42_app.interactions.visit(
        target_name=tool_name,
        cancel=[],
        resume=[],
        start=_start,
        extras={},
        state_binding=None,
        receives_outcome=False,
    )
    return visit_return(outcome)


async def _fire_schedule(target_name: str, arguments: Any, signals: JobSignals, schedule: str, job_id: str) -> Any:
    """Fire ``schedule``'s job through the schedule door under the schedule's bind, a refusal recorded on its row.

    A ``tool`` target's fire returns what its visit returns (:func:`visit_return`); a ``session`` or ``agent``
    target's the input a session holds for it, ``None`` where its start program built none. A fire at a session that
    fails after the bind is recorded on the row as a refused one is: the schedule's fires are recorded there.

    The schedule is read from its store at the fire: its owner as it then is is the one the bound
    key must belong to, and the fire is a use of the schedule, refused while it is disabled. A
    schedule no longer stored fires nothing. A bound fire clears the row's error only where the
    read shows one.
    """
    store = _schedule_fire_store()
    stored = await store.read(schedule)
    if stored is None:
        raise RecordOutOfReachError(SCHEDULE_KIND, schedule)
    record = owned_schedule(stored)
    async with AsyncExitStack() as stack:
        try:
            await stack.enter_async_context(
                tai42_app.interactions.bound_execution_identity_for_fire(
                    signals.runs_as, signals.fingerprint, owner=record.owner
                )
            )
            await tai42_app.ownership.check(record, OwnershipAct.USE, name=schedule, feature=SCHEDULE_FEATURE)
        except Exception as refusal:
            await store.set_fire_error(
                schedule, ScheduleRowError(message=str(refusal), at_iso=datetime.now(UTC).isoformat())
            )
            raise
        if stored.error is not None:
            await store.set_fire_error(schedule, None)
        if signals.target_kind == "tool":
            return visit_return(
                await fire_schedule_door(
                    target_name,
                    arguments,
                    subject=signals.subject,
                    state_binding=signals.state_binding,
                    contract=signals.contract,
                    receives_outcome=False,
                )
            )
        return await _fire_schedule_input(store, target_name, signals, schedule, job_id)


async def _fire_schedule_input(
    store: ScheduleStore, target_name: str, signals: JobSignals, schedule: str, job_id: str
) -> Any:
    """Hand ``schedule``'s fire at a session or an agent over; a failure is recorded as the row's error, then raised."""
    target_kind = signals.target_kind
    if target_kind is None or target_kind == "tool" or signals.schedule_input is None:
        raise TypeError(f"schedule {schedule!r}'s job at a {target_kind} target carries no input")
    try:
        handed = await fire_schedule_input(
            target_kind,
            target_name,
            signals.schedule_input,
            schedule=schedule,
            input_id=job_id,
            subject=signals.subject,
            state_binding=signals.state_binding,
            contract=signals.contract,
        )
    except Exception as failure:
        await store.set_fire_error(
            schedule, ScheduleRowError(message=str(failure), at_iso=datetime.now(UTC).isoformat())
        )
        raise
    return None if handed is None else handed.model_dump(mode="json")


@dataclass
class _FireStoreSlot:
    store: ScheduleStore | None = None


_FIRE_STORE = _FireStoreSlot()


def register_schedule_fire_store(store: ScheduleStore) -> None:
    """Make ``store`` the schedule store a schedule's job records its refused fire on.

    Registered with the store a backend's schedule tools read
    (:func:`~tai42_kit.backend.schedule_tools.register_schedule_tools`), so a row's ``error`` is read
    where the fire writes it.
    """
    _FIRE_STORE.store = store


def _schedule_fire_store() -> ScheduleStore:
    store = _FIRE_STORE.store
    if store is None:
        raise RuntimeError("a schedule's job fired in a process whose backend registered no schedule store")
    return store


def visit_return(outcome: VisitOutcome) -> Any:
    """The worker-job return for a ``visit``-driven run: the result, else the re-park sentinel, else ``None``.

    A receiver-less run returns its terminal value (``kind="result"``); a park — caller asks
    (``kind="asks"``) or user-only (``kind="parked"``) — returns the re-park sentinel so the recorded
    job outcome is the ``SuspendedInteraction`` a parking tool returns; a run that started nothing
    returns ``None``.
    """
    if outcome.kind == "result":
        return outcome.result
    if outcome.kind in ("asks", "parked"):
        return outcome.suspended
    return None


__all__ = [
    "JobSignals",
    "backend_fire",
    "fire_in_job_frame",
    "job_frame",
    "pop_job_signals",
    "register_schedule_fire_store",
    "visit_return",
]
