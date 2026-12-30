"""How the drive of an answer ends for a receiver that waits for it inline.

What the receiver reads is handed to it and to no door; the answer's due record is cleared, and the state writes held
for the reply follow the receiver's turn. An end it never came to read goes to the door of the run it is the end of.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from tai42_contract.interactions import (
    ParkRunTakenDownError,
    ResumeHandedOff,
    RunFailed,
    RunTerminalFailed,
)
from tai42_contract.states import StateContext
from tai42_kit.interactions.park_index import DriveInProgressError
from tai42_kit.utils.uncancellable_wait import finish_after_failure, finish_through_cancellation

from tai42_skeleton.interactions.continuation_due import clear_due, leave_to_live_drive, make_due_now
from tai42_skeleton.interactions.delivery_ladder import is_nonterminal
from tai42_skeleton.interactions.door_delivery import deliver_taken_run
from tai42_skeleton.interactions.park_turn_writes import held_turn, settle_resumed_turn_writes
from tai42_skeleton.interactions.received_run import ReceivedRun, TakenRun, receiving_run
from tai42_skeleton.interactions.run_end import TakenEnd
from tai42_skeleton.interactions.store import InteractionStore

__all__ = [
    "RunDrivenElsewhereError",
    "end_live_raise",
    "read_taken_run",
    "resolve_live",
    "serving_receiver",
    "turn_away_where_handed_off",
]

# The longest a drive that broke off waits for the end nobody read to reach its door: one fire of an address.
_UNREAD_END_TIMEOUT_SECONDS = 30.0


class RunDrivenElsewhereError(DriveInProgressError):
    """The answer was the last its run waited on, and another worker drives that run on.

    The platform knows the question alone, so the error names it in place of a thread and a step.
    """

    def __init__(self, interaction_id: str) -> None:
        """Name the question answered."""
        self.interaction_id = interaction_id
        RuntimeError.__init__(
            self, f"the answer to {interaction_id!r} is in and a drive of its run is in progress elsewhere"
        )


def turn_away_where_handed_off(interaction_id: str, result: Any) -> None:
    """Raise :class:`RunDrivenElsewhereError` where ``result`` has no end for the receiver that waits, nor any wait."""
    if isinstance(result, ResumeHandedOff):
        raise RunDrivenElsewhereError(interaction_id)


def read_taken_run(received: ReceivedRun, taken: TakenRun) -> TakenEnd:
    """What the receiver reads: the end of ``taken``, settled whole, or its wait; ``received`` notes it read.

    Raises:
        RunTerminalFailed: The run failed.
    """
    received.read = taken
    end = taken.end
    if isinstance(end.result, RunFailed):
        raise RunTerminalFailed(end.result.outcome, reply=end.result.reply, run_delivery_id=end.run_delivery_id)
    return end


@asynccontextmanager
async def serving_receiver(
    store: InteractionStore, interaction_id: str, *, receives_outcome: bool
) -> AsyncIterator[ReceivedRun]:
    """Around the whole drive of an answer: what its receiver is to read is taken, and never lost.

    The drive's return, or the :class:`RunTerminalFailed` a failed end is raised as, is the one end it reads. Every
    other end taken, one taken once that was read among them, is delivered to the door of its run: its waiter is noted
    served, so no redelivery of the answer sends it. Where the drive ends in any other raise, a cancel included,
    nothing was read.
    """
    with receiving_run(interaction_id, receives_outcome=receives_outcome) as received:
        try:
            yield received
        except BaseException as exc:
            read = received.read if isinstance(exc, RunTerminalFailed) else None
            if not _unread(received, read):
                raise
            await finish_after_failure(
                _deliver_unread(store, received, read),
                exc,
                timeout_seconds=_UNREAD_END_TIMEOUT_SECONDS,
                what=f"delivering the ends taken for the receiver of {interaction_id!r}, which nobody read,",
            )
        if _unread(received, received.read):
            await finish_through_cancellation(
                _deliver_unread(store, received, received.read),
                what=f"delivering the ends taken for the receiver of {interaction_id!r}, which nobody read,",
            )


def _unread(received: ReceivedRun, read: TakenRun | None) -> list[TakenRun]:
    """The ends ``received`` holds beside ``read``, each owed to its run's door; a wait is owed to none."""
    return [taken for taken in received.all_taken if taken is not read and not is_nonterminal(taken.end.result)]


async def _deliver_unread(store: InteractionStore, received: ReceivedRun, read: TakenRun | None) -> None:
    for taken in _unread(received, read):
        await deliver_taken_run(store, taken)


async def resolve_live(
    store: InteractionStore,
    interaction_id: str,
    park_context: StateContext | None,
    drive_context: StateContext | None,
    *,
    owed: bool,
    taken: TakenRun | None = None,
) -> None:
    """A live receiver's resolution of the park: clear its due record, then settle the held writes of what it reads.

    Where the drive left a waiting run untold (``owed``), the record is made due at once in place of cleared, the
    writes settled first: its redelivery then tells what is left, and nothing of the reply is its to land.

    The park turn's held writes, and those held under the door's turn of the run the receiver reads (``taken``), follow
    the turn the receiver's reply lands under (:func:`settle_resumed_turn_writes`). The order is the design: while the
    due record stands, the reaper may still re-drive the run under the park's own context and land its reply under the
    park turn, which must find the writes there. A failed settle is counted and raised by the outbox to the receiver,
    whose turn then lands without the reply.
    """
    if not owed:
        await clear_due(store, interaction_id)
    park_turn = held_turn(park_context)
    await settle_resumed_turn_writes(park_turn, drive_context)
    taken_turn = None if taken is None else held_turn(taken.door.state_context)
    if taken_turn != park_turn:
        await settle_resumed_turn_writes(taken_turn, drive_context)
    if owed:
        await make_due_now(store, interaction_id)


async def end_live_raise(
    store: InteractionStore,
    raised: RunTerminalFailed | ParkRunTakenDownError | DriveInProgressError,
    *,
    interaction_id: str,
    run_delivery_id: str | None,
    park_context: StateContext | None,
    drive_context: StateContext | None,
    owed: bool,
    taken: TakenRun | None,
) -> None:
    """End a drive whose live receiver reads ``raised``, by the type of ``raised`` alone.

    A ``RunTerminalFailed`` recorded its end and a run taken down has none: the park is resolved. A live drive of the
    step keeps the record, its deadline moved. ``taken`` is what the receiver reads only where ``raised`` is its
    failure.
    """
    if isinstance(raised, DriveInProgressError):
        await leave_to_live_drive(store, interaction_id, run_delivery_id)
    else:
        await resolve_live(
            store,
            interaction_id,
            park_context,
            drive_context,
            owed=owed,
            taken=taken if isinstance(raised, RunTerminalFailed) else None,
        )
