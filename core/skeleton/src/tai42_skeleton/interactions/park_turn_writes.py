"""What a parked run does to the state writes its park turn held for the reply.

A park's state context names the turn (``StateContext.turn_id``) whose held state writes the run
carries until its reply is sent. Each one follows the turn the run's reply lands under. A live
receiver settles them, once it has cleared the park's continuation-due record, by the turn its reply
lands under (:func:`settle_resumed_turn_writes`). A receiver-less re-park parks them
(:func:`park_turn_writes`): no record lands to park them, and they wait for the resumed turn's reply.
A run taken down ends without a reply, so what its turn held is finished unmade
(:func:`finish_turn_writes_unmade`): the participant never reads that reply.
"""

from __future__ import annotations

import logging

from tai42_contract.states import StateContext

from tai42_skeleton.states.outbox.keys import subject_keys_of
from tai42_skeleton.states.outbox.outcome import (
    finish_outcome_writes_unmade,
    park_outcome_writes,
    rekey_outcome_writes,
)

logger = logging.getLogger(__name__)

__all__ = ["finish_turn_writes_unmade", "held_turn", "park_turn_writes", "settle_resumed_turn_writes"]


def held_turn(park_context: StateContext | None) -> str | None:
    """The turn the resumed run's held state writes are keyed under: the park context's turn, if any."""
    return park_context.turn_id if park_context is not None else None


async def settle_resumed_turn_writes(park_turn: str | None, drive_context: StateContext | None) -> None:
    """Settle the park turn's held writes by the turn a live receiver's reply lands under.

    Called by the live receiver's resolution of the park, right AFTER it cleared the park's
    continuation-due record: while that record stands it names the park's own context as the run's
    re-drive, whose reply lands under the park turn and must find the writes there.

    * A park that named no turn held nothing.
    * A receiver with no turn lands no record whose delivery status could apply them: the park
      turn's held writes are finished unmade.
    * A receiver on the park turn itself lands its reply there: nothing moves.
    * A receiver on another turn lands its reply there: the park turn's held writes move to it,
      widened by the resumed run's subjects.

    A failed move or finish is counted and raised by the outbox.
    """
    if park_turn is None:
        return
    if drive_context is None or drive_context.turn_id is None:
        await finish_outcome_writes_unmade(park_turn)
    elif drive_context.turn_id != park_turn:
        await rekey_outcome_writes(
            park_turn, drive_context.turn_id, subject_keys_of(drive_context.addressed_subjects())
        )


async def park_turn_writes(park_context: StateContext | None, interaction_id: str) -> None:
    """Park what the re-parked run's turn holds for its reply; a failure is logged, never raised.

    A receiver-less re-park lands no record, so nothing else parks the writes its drive held: they
    wait for the resumed turn's reply and hold nothing up meanwhile. A raise here would keep the due
    record and have the reaper re-drive a run that already re-parked; the failure is logged and
    the rows stay awaiting until the next resume.
    """
    turn_id = held_turn(park_context)
    try:
        await park_outcome_writes(turn_id)
    except Exception:
        logger.error(
            "interaction %s re-parked, but the state writes turn %s held for its reply were not parked; "
            "they hold their subjects up until the next resume",
            interaction_id,
            turn_id,
            exc_info=True,
        )


async def finish_turn_writes_unmade(turn_id: str | None) -> None:
    """Finish what the park turn ``turn_id`` holds unmade: its run ended without a reply.

    No reply means no delivery status that could apply the writes, so they never apply. A run
    whose park named no turn holds nothing. A failure is counted and raised by the outbox.
    """
    if turn_id is not None:
        await finish_outcome_writes_unmade(turn_id)
