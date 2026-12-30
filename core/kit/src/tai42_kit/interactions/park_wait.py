"""Who waits for a parked step, and the kit's acts towards them: deliver the step's end, grow, give up, kill.

A step's waiters are the runs that wait for its end, each parked in its own driver's index on the chain key its
routing names (:class:`~tai42_kit.interactions.park_index.Waiter`). The kit alone walks them, across every registered
driver (:mod:`tai42_kit.interactions.park_drivers`).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, AsyncExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime
from typing import Any, Final

from tai42_contract.app import tai42_app
from tai42_contract.errors import ErrorKind
from tai42_contract.interactions import (
    ParkSignal,
    ResumeHandedOff,
    RunEnd,
    RunFailed,
    RunIdentityUnboundError,
    RunTerminalFailed,
    SuspendedInteraction,
    chained_door,
    chained_holder_landing,
    declare_holder_caller_ask_landing,
    drive_is_redelivered,
    get_chained_resume,
    reset_resumed_lineage,
    set_resumed_lineage,
)

from tai42_kit.interactions.park_adoption import fire_terminal_chain, is_chained_park_key
from tai42_kit.interactions.park_drivers import (
    ParkDriver,
    ParkGiveUpFailure,
    ParkKillNotReadyError,
    ParkKillOwnerMissingError,
    owner_of,
    park_drivers,
)
from tai42_kit.interactions.park_index import (
    Barrier,
    BarrierNotFoundError,
    BufferResult,
    DriveInProgressError,
    MemberAnsweredError,
    ParkIndex,
    ParkIndexError,
    ResolutionMissingError,
    ResolutionRecord,
    WaitCycleError,
    Waiter,
)
from tai42_kit.interactions.park_nesting import nesting_of_key
from tai42_kit.interactions.park_waited import WaitedStep, waited_step

__all__ = [
    "WaiterNotParkedError",
    "barrier_where_run_stands",
    "bound_waiter",
    "buffer_answer",
    "deliver_end",
    "failed_end",
    "follow_waited_steps",
    "give_up",
    "grow_waiters",
    "held_landing",
    "kill",
    "leave_waited_runs",
    "raised_failure",
    "unbound_failure",
]

logger = logging.getLogger(__name__)

# The steps the walk around this call is ending now, each by its barrier's key.
_ending: Final[ContextVar[frozenset[str]]] = ContextVar("tai42_ending_steps", default=frozenset())


class WaiterNotParkedError(ParkIndexError):
    """A waiter of a step's end has no entry yet: it is between its dispatch's return and its own park."""

    def __init__(self, key: str) -> None:
        """Name the waiter's chain key."""
        self.key = key
        super().__init__(f"the run waiting under {key!r} has not parked yet")


async def bound_waiter(until: datetime | None) -> Waiter | None:
    """The run that waits under the chain routing bound now, for the step it is written on; ``None`` for none.

    Called before that write: the platform holds the run's door from here on, for a wait to ``until``, the step's latest
    deadline. The door and the declaration are those the run made its dispatch under, whatever run is driven now.
    """
    routing = get_chained_resume()
    if routing is None:
        return None
    door = chained_door()
    if door is not None:
        await tai42_app.interactions.record_waiter(routing.chain_key, door, until=until)
    return Waiter(routing, None if door is None else door.run_delivery_id, chained_holder_landing())


async def buffer_answer(index: ParkIndex, thread_id: str, step: str, member_id: str, answer: Any) -> BufferResult:
    """Buffer one member's answer (:meth:`ParkIndex.buffer`), whoever gives it and waits written as a waiter with it.

    Raises:
        BarrierNotFoundError, KeyError, StepAlreadyResolvedError: As the buffer does.
        MemberAnsweredError: The member holds a different answer; nothing is written, and the platform holds no door
            for a giver that is no waiter of the step.
        WaitCycleError: The answer's giver is nested in a call the step waits for; nothing is written, and the platform
            holds no door for it.
    """
    waiter = await _answering_waiter(index, thread_id, step)
    try:
        return await index.buffer(thread_id, step, member_id, answer, waiter=waiter)
    except WaitCycleError:
        await _drop_door(waiter)
        raise
    except MemberAnsweredError:
        barrier = await index.read_barrier(thread_id, step)
        if (
            waiter is not None
            and barrier is not None
            and all(waiting.chain_key != waiter.chain_key for waiting in barrier.waiters)
        ):
            await _drop_door(waiter)
        raise


async def _answering_waiter(index: ParkIndex, thread_id: str, step: str) -> Waiter | None:
    """:func:`bound_waiter` for the run that answers a question of a step standing already, till its latest deadline."""
    if get_chained_resume() is None:
        return None
    barrier = await index.read_barrier(thread_id, step)
    return await bound_waiter(None if barrier is None else barrier.latest_deadline())


async def _drop_door(waiter: Waiter | None) -> None:
    """Have the platform forget the door of ``waiter``, whose wait never began."""
    if waiter is not None:
        await tai42_app.interactions.forget_waiter(waiter.chain_key)


def held_landing(barrier: Barrier) -> AbstractContextManager[None]:
    """Declare, around the drive of the step of ``barrier``, the caller-ask landing of the run that holds it.

    Where nobody waits inline for the drive, that is the declaration a waiter of the step stood under as a holder.
    Nothing is declared where one does wait, whose own stands, or where no waiter made one.
    """
    if not drive_is_redelivered():
        return nullcontext()
    landing = next((waiter.holder_landing for waiter in barrier.waiters if waiter.holder_landing is not None), None)
    return nullcontext() if landing is None else declare_holder_caller_ask_landing(landing)


@contextmanager
def _nested_as(waiter: Waiter, nesting: tuple[str, ...]) -> Iterator[None]:
    """Be nested inside in the calls ``nesting``, where the run of ``waiter`` is; they and its own key are admitted."""
    lineage = set_resumed_lineage(nesting)
    try:
        with tai42_app.interactions.chain_keys_admitted((*nesting, waiter.chain_key)):
            yield
    finally:
        reset_resumed_lineage(lineage)


def failed_end(failure: RunTerminalFailed) -> RunFailed:
    """The failed end ``failure`` raises, as a value."""
    return RunFailed(outcome=failure.outcome, reply=failure.reply, run_delivery_id=failure.run_delivery_id)


def raised_failure(end: RunFailed) -> RunTerminalFailed:
    """The failure to raise for the failed end ``end``, the inverse of :func:`failed_end`."""
    return RunTerminalFailed(end.outcome, reply=end.reply, run_delivery_id=end.run_delivery_id)


async def _fire(record: ResolutionRecord, waiter: Waiter, *, notes: Any, abandoned: ParkGiveUpFailure | None) -> Any:
    """What firing the end of ``record`` at ``waiter`` comes to: the waiter's end, a raised failed one as a value."""
    given_up_with: ParkGiveUpFailure
    try:
        return await fire_terminal_chain(waiter.routing, record.value, notes=notes)
    except RunTerminalFailed as failure:
        return failed_end(failure)
    except Exception as exc:
        if abandoned is None:
            raise
        given_up_with = abandoned
        logger.warning(
            "the run waiting under %r cannot be told the end of step %r of thread %r, and is given up on: %s",
            waiter.chain_key,
            record.step,
            record.thread_id,
            exc,
        )
    return await _give_up_on_waiter(record, waiter, given_up_with)


async def _give_up_on_waiter(record: ResolutionRecord, waiter: Waiter, abandoned: ParkGiveUpFailure) -> Any:
    """Give up on ``waiter``'s own step under its own chain key; a waiter with no step left fails under that key."""
    failure = abandoned._replace(
        message=f"the end of step {record.step!r} of thread {record.thread_id!r} was not told: {abandoned.message}",
        answer_abandoned=True,
    )
    end = await give_up(waiter.chain_key, failure)
    return RunFailed(outcome=dict(abandoned.outcome), run_delivery_id=waiter.chain_key) if end is None else end


def unbound_failure(refusal: RunIdentityUnboundError, *, answer_abandoned: bool) -> ParkGiveUpFailure:
    """The failure a run is given up with whose own identity is refused."""
    text, error_type = str(refusal), type(refusal).__name__
    outcome = {"status": "error", "error_type": error_type, "error": text}
    return ParkGiveUpFailure(outcome, text, error_type, ErrorKind.UNAUTHORIZED, False, answer_abandoned)


def _went_on(owned: tuple[ParkDriver, dict[str, Any]] | None) -> bool:
    """Whether the run whose key is held as ``owned`` went on without the call."""
    return owned is not None and owned[0].index.tombstone_kind(owned[1]) == "detached"


async def _tell(
    index: ParkIndex, record: ResolutionRecord, waiter: Waiter, *, abandoned: ParkGiveUpFailure | None
) -> None:
    """Fire the end of ``record`` at ``waiter``, in its run's frame, and report what that run comes to to the platform.

    Reported is its end or its wait; of a run whose end was handed on, each run it was handed to is reported in its own
    turn.

    The notes on the end go with it to a run of the driver that noted them alone, the one ``index`` is of.
    A waiter that went on without the call is told nothing. With ``abandoned``, one that cannot be told is given up on
    instead (:func:`_give_up_on_waiter`), and one whose own identity is refused is so at once: it can never go on.
    """
    owned = await owner_of(waiter.chain_key)
    if _went_on(owned):
        return
    if owned is None and abandoned is None:
        raise WaiterNotParkedError(waiter.chain_key)
    nesting = await nesting_of_key(waiter.chain_key)
    refusal: RunIdentityUnboundError | None = None
    async with AsyncExitStack() as frame:
        try:
            await frame.enter_async_context(tai42_app.interactions.waiter_frame(waiter.chain_key))
        except RunIdentityUnboundError as exc:
            refusal = exc
            await frame.enter_async_context(tai42_app.interactions.waiter_frame(waiter.chain_key, unbound=True))
        with _nested_as(waiter, nesting):
            if refusal is not None:
                end = await _give_up_on_waiter(record, waiter, unbound_failure(refusal, answer_abandoned=True))
            elif owned is None and abandoned is not None:
                end = await _give_up_on_waiter(record, waiter, abandoned)
            else:
                own = owned is not None and owned[0].index.namespace == index.namespace
                end = await _fire(record, waiter, notes=record.notes if own else None, abandoned=abandoned)
        if refusal is not None and isinstance(end, ParkSignal):
            logger.error(
                "the run waiting under %r ends failed, and whoever waits for it is told: %s", waiter.chain_key, refusal
            )
        elif not isinstance(end, ResumeHandedOff):
            await tai42_app.interactions.deliver_run_end(end, waiter.chain_key, refusal=refusal)


async def _platforms_end(record: ResolutionRecord) -> Any:
    """What the platform delivers for the step of ``record``, nobody waiting for it inline.

    The end of the outermost run of a tree is the platform's to deliver. That of a call is its waiters', and goes out
    under the key the call was made under only where every one of them went on without it.
    """
    if record.returned is not None:
        return record.returned[0]
    if record.under is None:
        return record.value
    for waiter in record.waiters:
        if not _went_on(await owner_of(waiter.chain_key)):
            return ResumeHandedOff()
    if isinstance(record.value, RunFailed):
        return record.value.model_copy(update={"run_delivery_id": record.under})
    return RunEnd(run_delivery_id=record.under, result=record.value)


def _receivers_end(record: ResolutionRecord) -> Any:
    """What a run that waits inline for the drive reads: the run's own end, or the result of the call it answered."""
    if record.under is None or isinstance(record.value, RunFailed):
        return record.value
    return RunEnd(run_delivery_id=None, result=record.value)


async def _parked_again(index: ParkIndex, record: ResolutionRecord) -> None:
    """Make up the growth a re-park may have lost after its write, where the step it parked on still stands."""
    parked_next = _parked_next(record)
    if parked_next is None:
        return
    entry = await index.read_entry(parked_next)
    if entry is None or index.tombstone_kind(entry) != "live":
        return
    thread_id, step = index.entry_coordinates(entry)
    barrier = await index.read_barrier(thread_id, step)
    if barrier is not None:
        await follow_waited_steps(index, thread_id, step, again=True)
        await grow_waiters(index, thread_id, step, barrier.latest_deadline())


async def deliver_end(index: ParkIndex, record: ResolutionRecord, *, abandoned: ParkGiveUpFailure | None = None) -> Any:
    """Deliver the end ``record`` holds to each of its waiters it has not reached; return what the caller hands on.

    Called inside the platform's drive. Each waiter is fired the end along its routing, in its own door's frame; an
    aborted end, a failure, is fired as one. What the waiter's run comes to, its end or its wait, is reported to the
    platform (``deliver_run_end``), and the waiter then noted served. One that went on without the call is noted served
    and told nothing. A raise propagates before its waiter is noted, so the next delivery fires it and those after it.

    A run that waits for this drive inline, and is a waiter, is neither fired nor noted: it reads the end returned.
    Where that never reaches it, the platform's next delivery, which nobody waits for inline, fires it as any other.
    Beside it, a waiter that cannot be told because a run has not parked yet is left unnoted, the others are told, and
    the platform is told that a delivery is still owed.

    ``abandoned``: the failure the platform gave the answer up with, at its bound. A waiter that cannot be told is then
    given up on in its own driver's index, under its own chain key, and its own waiters told so by this same rule; one
    that never parked fails under its chain key with nothing ended. A waiter whose own identity is refused is given up
    on so at any delivery.

    Returned: to a run that waits inline, the run's own end, or the result of the call made under the record's key as a
    ``RunEnd`` that names no run. To the platform, the run's own end; of a call, ``ResumeHandedOff`` where a
    waiter was told, else the call's end under its own key. The record keeps the platform's with its last mark. A step
    whose run parked again returns its wait, its waiters grown as the re-park grows them.

    Raises:
        WaiterNotParkedError: A waiter has not parked yet, and nobody waits for the drive inline.
        ResolutionMissingError: ``record`` is gone from ``index``.
        RuntimeError: No drive of the platform is around the call.
    """
    if record.resolution == "suspended":
        await _parked_again(index, record)
        return record.value
    received = not drive_is_redelivered()
    routing = get_chained_resume()
    if not received:
        await _tell_all(index, record, record.unserved(), abandoned=abandoned)
        return await _platforms_end(record)
    await _tell_beside(index, record, None if routing is None else routing.chain_key, abandoned=abandoned)
    return _receivers_end(record)


async def _tell_all(
    index: ParkIndex,
    record: ResolutionRecord,
    owed: tuple[Waiter, ...],
    *,
    abandoned: ParkGiveUpFailure | None = None,
) -> None:
    """Tell each waiter of ``owed``, and note each served as it is told, with the last what the platform delivers."""
    for at, waiter in enumerate(owed, start=1):
        await _tell(index, record, waiter, abandoned=abandoned)
        await _served(index, record, waiter, returned=(await _platforms_end(record),) if at == len(owed) else None)


async def _tell_beside(
    index: ParkIndex, record: ResolutionRecord, inline: str | None, *, abandoned: ParkGiveUpFailure | None
) -> None:
    """Tell each waiter but the run that waits inline under ``inline``; one not parked yet is the platform's to tell.

    What the platform delivers for the step is noted where no waiter is left, and as nothing where one is the
    platform's to tell: the run that waits inline takes the end.
    """
    owed = record.unserved()
    left = {waiter.chain_key for waiter in owed}
    unparked = False
    for waiter in owed:
        if waiter.chain_key == inline:
            continue
        try:
            await _tell(index, record, waiter, abandoned=abandoned)
        except WaiterNotParkedError:
            unparked = True
            continue
        left.discard(waiter.chain_key)
        await _served(index, record, waiter, returned=None if left else (await _platforms_end(record),))
    if unparked:
        await index.note_returned(record, ResumeHandedOff())
        tai42_app.interactions.owe_delivery()


async def _served(index: ParkIndex, record: ResolutionRecord, waiter: Waiter, *, returned: tuple[Any] | None) -> None:
    """Note ``waiter`` served on ``record``, with the last what the platform delivers; its door is needed no more."""
    await index.mark_served(record, waiter.chain_key, returned=returned)
    await tai42_app.interactions.forget_waiter(waiter.chain_key)


async def grow_waiters(index: ParkIndex, thread_id: str, step: str, deadline: datetime | None) -> None:
    """Move each waiter of a live step, and each of theirs, out to wait at least to ``deadline``; never earlier.

    A waiter's park, its barrier, its live set and its deadline grow (``extend_horizon``), at most to its driver's
    bound, and its driver keeps its run state, and the platform its door, as long. A waiter that has not parked
    reads the step's deadline at its own park; one that went on without the call keeps its tombstone as long; one
    whose step ended is left.

    Raises:
        BarrierNotFoundError: The step is gone.
    """
    await _grow(index, thread_id, step, deadline, set())


async def _grow(index: ParkIndex, thread_id: str, step: str, deadline: datetime | None, seen: set[str]) -> None:
    barrier = await index.read_barrier(thread_id, step)
    if barrier is None:
        raise BarrierNotFoundError(thread_id, step)
    for waiter in barrier.waiters:
        if waiter.chain_key in seen:
            continue
        seen.add(waiter.chain_key)
        owned = await owner_of(waiter.chain_key)
        if owned is None:
            await tai42_app.interactions.keep_waiter(waiter.chain_key, until=deadline)
            continue
        driver, entry = owned
        kind = driver.index.tombstone_kind(entry)
        if kind == "detached":
            await driver.index.extend_horizon(waiter.chain_key, deadline)
        if kind != "live":
            continue
        await _grow_waiter(driver, waiter.chain_key, entry, deadline, seen)


def _bounded(deadline: datetime | None, bound: datetime | None) -> datetime | None:
    if deadline is None or bound is None:
        return bound if deadline is None else deadline
    return min(deadline, bound)


async def _grow_waiter(
    driver: ParkDriver, key: str, entry: dict[str, Any], deadline: datetime | None, seen: set[str]
) -> None:
    from tai42_kit.llm.checkpoint.providers import checkpoint_needed_until

    target = _bounded(deadline, driver.horizon_bound(entry))
    thread_id, step = driver.index.entry_coordinates(entry)
    barrier = await driver.index.read_barrier(thread_id, step)
    if barrier is None:
        return
    held = barrier.deadlines.get(key)
    if held is not None and (target is None or held > target):
        return
    await driver.index.extend_horizon(key, target)
    if target is not None:
        await driver.keep_thread(entry, checkpoint_needed_until(target))
    await tai42_app.interactions.keep_waiter(key, until=target)
    await _grow(driver.index, thread_id, step, target, seen)


async def follow_waited_steps(index: ParkIndex, thread_id: str, step: str, *, again: bool = False) -> None:
    """Hold a step just parked, and its waiters, as long as each run it waits for may still wait.

    For the driver that parked it, after its write: a step waited for that grew between the driver's read of its
    deadline and that write found no park to grow. A step that ended, or that waits for none, is left as it is, and so
    is one already held as long; ``again`` holds that one anew, for a growth that may have stopped half-way.
    """
    barrier = await index.read_barrier(thread_id, step)
    if barrier is None:
        return
    for member in barrier.open_members():
        if not is_chained_park_key(member):
            continue
        waited = await waited_step(member)
        theirs = None if waited is None else await waited.index.read_barrier(waited.thread_id, waited.step)
        owned = await owner_of(member)
        if theirs is None or owned is None or owned[0].index.tombstone_kind(owned[1]) != "live":
            continue
        driver, entry = owned
        target = _bounded(theirs.latest_deadline(), driver.horizon_bound(entry))
        held = barrier.deadlines.get(member)
        if again or (held is not None and (target is None or held < target)):
            await _grow_waiter(driver, member, entry, target, {member})


async def give_up(key: str, failure: ParkGiveUpFailure) -> Any:
    """Give up on the step ``key`` is of with ``failure``, and deliver its end; ``None`` where no driver holds a step.

    A resolved step delivers its recorded end. A live one first leaves the runs it waits on, as a killed step does
    (:func:`kill`), then is ended by its driver with ``failure`` and its failed end delivered (:func:`deliver_end`,
    whose value this returns). A raise of a fire propagates, but where ``failure`` says the platform has abandoned
    the answer: a waiter that cannot be told is then given up on in its turn.

    Raises:
        DriveInProgressError: Another worker drives the step, or a run it alone waited on, and that one's driver was
            asked to stop the drive.
        BarrierNotFoundError: The step ended or expired since its entry was read.
        BarrierFieldsUnreadError: A consumer field was written onto the step's barrier as it was given up on.
        ResolutionMissingError: The step resolved and its record is gone.
    """
    owned = await owner_of(key)
    if owned is None:
        return None
    driver, entry = owned
    index = driver.index
    kind = index.tombstone_kind(entry)
    if kind == "detached":
        return None
    if kind == "resolved":
        thread_id, step = index.tombstone_coordinates(entry)
        resolved = await index.read_resolution(thread_id, step)
        if resolved is None:
            raise ResolutionMissingError(thread_id, step)
        return await deliver_end(index, resolved, abandoned=_abandoned(failure))
    thread_id, step = index.entry_coordinates(entry)
    async with index.claim(thread_id, step) as lease:
        barrier = await index.read_barrier(thread_id, step)
        if barrier is None:
            raise BarrierNotFoundError(thread_id, step)
        await leave_waited_runs(index, thread_id, step, barrier, failure.message)
        value = await driver.give_up_step(lease, barrier, failure)
        record = await index.finalize(
            lease,
            member_ids=list(barrier.expected),
            resolution="terminal",
            value=value,
            fields_read=barrier.fields_read(),
        )
    return await deliver_end(index, record, abandoned=_abandoned(failure))


def _abandoned(failure: ParkGiveUpFailure) -> ParkGiveUpFailure | None:
    return failure if failure.answer_abandoned else None


async def kill(key: str, reason: str, *, continuation_tool: str | None, run_delivery_id: str | None) -> None:
    """End the step ``key`` is of for ``reason``, across drivers: for a run taken down, or the step alone.

    ``continuation_tool`` is the continuation of a park id, ``None`` for a chained call's key. ``run_delivery_id`` is
    the run taken down, ``None`` where the step alone is ended.

    A live step first leaves the runs it waits on (:func:`leave_waited_runs`), then is ended by its driver and
    recorded aborted; a step whose run parked again since is followed to the step it parked on next, ended so. Then
    each waiter the end did not reach is taken down by this same rule where it is of the run taken down, and told the
    end where it is not: that run goes on, and its own end goes to its own door. An aborted record stays, a suspended
    one leads on, any other is dropped. Idempotent: a kill redelivered finds what it left. Called
    in the platform's frame of the kill.

    Raises:
        ParkKillOwnerMissingError: No driver holds ``key``, where one must: a chained call's key, or a park whose
            continuation a registered driver binds.
        ParkKillNotReadyError: The step's barrier is gone while its entry is live.
        DriveInProgressError: Another worker drives the step, or a run it alone waited on, and that one's driver was
            asked to stop the drive.
        BarrierFieldsUnreadError: A consumer field was written onto the step's barrier as it was ended.
        WaiterNotParkedError: A waiter to be told the end has not parked yet.
    """
    await _kill(key, reason, continuation_tool, run_delivery_id, set())


async def _kill(
    key: str, reason: str, continuation_tool: str | None, run_delivery_id: str | None, seen: set[str]
) -> None:
    seen.add(key)
    owned = await owner_of(key)
    if owned is None:
        if is_chained_park_key(key):
            raise ParkKillOwnerMissingError(key, "no driver holds this chained call yet")
        if any(driver.continuation_tool == continuation_tool for driver in park_drivers()):
            raise ParkKillOwnerMissingError(key, f"its driver ({continuation_tool!r}) has not recorded this park yet")
        return
    driver, entry = owned
    await _kill_entry(driver, key, entry, reason, run_delivery_id, seen)


async def _kill_entry(
    driver: ParkDriver, key: str, entry: Mapping[str, Any], reason: str, run_delivery_id: str | None, seen: set[str]
) -> None:
    """End the step of ``key``'s ``entry`` in ``driver``'s index, as :func:`kill` says."""
    index = driver.index
    kind = index.tombstone_kind(entry)
    if kind == "detached":
        return
    if kind == "resolved":
        thread_id, step = index.tombstone_coordinates(entry)
        record = await index.read_resolution(thread_id, step)
        if record is not None and record.resolution == "suspended":
            now = await _where_run_stands(index, record)
            if now is not None and now[0] not in seen:
                seen.add(now[0])
                await _kill_entry(driver, *now, reason, run_delivery_id, seen)
            return
        if record is not None:
            await _end_waiting(index, record, reason, run_delivery_id, seen)
            if record.resolution == "aborted":
                return
        await index.drop_resolution(thread_id, step, member_ids=[key])
        return
    record = await _abort_live_step(driver, key, entry, reason, seen)
    await _end_waiting(index, record, reason, run_delivery_id, seen)


async def _abort_live_step(
    driver: ParkDriver, key: str, entry: Mapping[str, Any], reason: str, seen: set[str]
) -> ResolutionRecord:
    """End the live step ``key`` is of by ``driver`` and record it aborted, once it left the runs it waits on.

    ``seen``: the keys of the steps this walk has reached.
    """
    index = driver.index
    thread_id, step = index.entry_coordinates(entry)
    lease = index.claim(thread_id, step)
    try:
        await lease.acquire()
    except DriveInProgressError:
        await driver.abort_live_drive(entry, reason)
        raise
    try:
        barrier = await index.read_barrier(thread_id, step)
        if barrier is None:
            raise ParkKillNotReadyError(key, "its step's barrier is gone while its entry is live")
        await leave_waited_runs(index, thread_id, step, barrier, reason, seen=seen)
        value = await driver.end_step(lease, barrier, reason)
        return await index.finalize(
            lease,
            member_ids=list(barrier.expected),
            resolution="aborted",
            value=value,
            fields_read=barrier.fields_read(),
        )
    finally:
        await lease.close()


async def leave_waited_runs(
    index: ParkIndex, thread_id: str, step: str, barrier: Barrier, reason: str, *, seen: set[str] | None = None
) -> None:
    """Take the step being ended, of ``barrier``, off each run it still waits on, and end those with no waiter left.

    Called by whoever ends the step, under its lease and before the step's end is recorded. Each run ended so leaves the
    runs it waits on by this same rule; one of a circle, that this walk is ending already, is ended once (``seen``: the
    keys of the steps the walk has reached). The outermost run of a tree goes on: its door still waits for its end.

    Raises:
        DriveInProgressError: Another worker drives a run left with nobody, and that one's driver was asked to stop.
    """
    seen = set() if seen is None else seen
    walked = _ending.set(_ending.get() | {index.barrier_key(thread_id, step)})
    try:
        for key in filter(is_chained_park_key, barrier.open_members()):
            waited = await _taken_off(key)
            if waited is None or waited.index.barrier_key(waited.thread_id, waited.step) in _ending.get():
                continue
            left = await waited.index.read_barrier(waited.thread_id, waited.step)
            if left is None or left.under is None:
                continue
            await _end_left_run(left, reason, seen)
    finally:
        _ending.reset(walked)


async def _taken_off(key: str) -> WaitedStep | None:
    """Take the waiter parked on ``key`` off the step it waits for; that step where no waiter is left on it.

    Where the pointer names a step whose run parked again, the waiter is taken off the step it parked on next.
    """
    waited = await waited_step(key)
    if waited is None:
        return None
    index = waited.index
    left = await index.remove_waiter(waited.thread_id, waited.step, key)
    if left is None:
        record = await index.read_resolution(waited.thread_id, waited.step)
        now = None if record is None else await _where_run_stands(index, record)
        if now is None or index.tombstone_kind(now[1]) != "live":
            return None
        waited = WaitedStep(index, *index.entry_coordinates(now[1]))
        left = await index.remove_waiter(waited.thread_id, waited.step, key)
    return waited if left == 0 else None


async def barrier_where_run_stands(key: str) -> Barrier | None:
    """The barrier of the live step the run parked with ``key`` among its members stands on now; ``None`` where none.

    That step while it stands; where it ended ``suspended``, the step its run parked on next, through every re-park.
    """
    owned = await owner_of(key)
    if owned is None:
        return None
    index, entry = owned[0].index, owned[1]
    if index.tombstone_kind(entry) == "resolved":
        record = await index.read_resolution(*index.tombstone_coordinates(entry))
        now = None if record is None else await _where_run_stands(index, record)
        if now is None:
            return None
        entry = now[1]
    if index.tombstone_kind(entry) != "live":
        return None
    return await index.read_barrier(*index.entry_coordinates(entry))


async def _where_run_stands(index: ParkIndex, record: ResolutionRecord) -> tuple[str, Mapping[str, Any]] | None:
    """Where the run of the step ended ``record`` stands now, through every re-park; each step is read once.

    The id and entry of the first step it parked on that did not end ``suspended`` in its turn; ``None`` for a record
    of any other end, or where a re-park's entry is gone.
    """
    passed: set[str] = set()
    parked_next = _parked_next(record)
    while parked_next is not None and parked_next not in passed:
        passed.add(parked_next)
        entry = await index.read_entry(parked_next)
        if entry is None:
            return None
        if index.tombstone_kind(entry) != "resolved":
            return parked_next, entry
        resolved = await index.read_resolution(*index.tombstone_coordinates(entry))
        if resolved is None or resolved.resolution != "suspended":
            return parked_next, entry
        parked_next = _parked_next(resolved)
    return None


def _parked_next(record: ResolutionRecord) -> str | None:
    """The id the run of a step ended ``suspended`` parked on next; ``None`` for any other end."""
    if record.resolution != "suspended" or not isinstance(record.value, SuspendedInteraction):
        return None
    return record.value.interaction_id


async def _end_left_run(barrier: Barrier, reason: str, seen: set[str]) -> None:
    """End the step of ``barrier``.

    By a question of its own it ends through the platform, which withdraws what the run asks; by a call it waits for
    where it has none.
    """
    members = [*barrier.open_members(), *barrier.outputs]
    question = next((member for member in members if not is_chained_park_key(member)), None)
    if question is None:
        await _kill(members[0], reason, None, None, seen)
    else:
        await tai42_app.interactions.abort_parked_step(question, reason=reason)


async def _end_waiting(
    index: ParkIndex, record: ResolutionRecord, reason: str, run_delivery_id: str | None, seen: set[str]
) -> None:
    """Take down each waiter the end of ``record`` did not reach that is of the run taken down; tell any other."""
    told: list[Waiter] = []
    for waiter in record.unserved():
        if run_delivery_id is None or waiter.door_run_id != run_delivery_id:
            told.append(waiter)
        elif waiter.chain_key not in seen:
            await _kill(waiter.chain_key, reason, None, run_delivery_id, seen)
    await _tell_all(index, record, tuple(told))
