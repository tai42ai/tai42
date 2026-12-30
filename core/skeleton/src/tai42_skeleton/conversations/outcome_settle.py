"""The record store's hand into what a turn held for its reply's outcome: arm on completion, settle on landing.

A record that enters ``pending_delivery`` calls :func:`arm_outcome_writes` before its reply is sent:
what the turn held before it parked, if anything is still parked, is re-armed as awaiting that reply.

A record's landing write calls :func:`settle_outcome_writes` with the record as it stored it, in an
announced status. The record decides what the turn held:

- a ``send`` record, a record of no turn and a record shed at intake settle nothing;
- an intake record whose reply is still pending (the visit parked) parks what the turn held: its
  reply comes from the resumed turn, and nothing waits on it meanwhile; so does the record of a
  message a session took, landing before or after the session's turn ended: its reply is never this
  record;
- a turn that landed without the run's reply — an ``error`` outcome, or one merged into or superseded
  by a later turn — finishes them unmade: the participant never read that reply;
- every other landing is the reply itself (taken by the medium, confirmed, refused by it, or a designed
  silence) and releases them with the record's first announced status, whichever of its landings settles
  them first.

A session's turn holds its writes after its replies went out: :func:`settle_replied_turn_writes` settles them
on those replies as they stand.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from tai42_skeleton.conversations.delivery_events import turn_id_of
from tai42_skeleton.conversations.models import (
    OVERLAP_DELIVERY_STATUSES,
    SUCCESSOR_ANSWER_STATUSES,
    ConversationRecord,
    DeliveryStatus,
)
from tai42_skeleton.states.outbox.outcome import (
    finish_outcome_writes_unmade,
    park_outcome_writes,
    rearm_outcome_writes,
    release_outcome_writes,
)

__all__ = ["arm_outcome_writes", "settle_outcome_writes", "settle_replied_turn_writes"]

logger = logging.getLogger(__name__)


def _landed_without_reply(record: ConversationRecord) -> bool:
    return (
        record.answer_status == "error"
        or record.delivery_status in OVERLAP_DELIVERY_STATUSES
        or record.answer_status in SUCCESSOR_ANSWER_STATUSES
    )


def _reply_is_anothers(record: ConversationRecord) -> bool:
    """Whether the reply to ``record``'s message is a later record's: a parked turn's, or the session's that took it."""
    return record.reply_pending or (
        record.origin == "client" and record.target_kind == "session" and not _landed_without_reply(record)
    )


def _first_announced(record: ConversationRecord) -> str:
    """The first announced status ``record`` landed in; a landed record that carries none raises."""
    if record.first_announced_status is None:
        raise ValueError(
            f"record {record.message_id} stands in {record.delivery_status.value!r} without its first announced status"
        )
    return record.first_announced_status.value


async def arm_outcome_writes(record: ConversationRecord) -> None:
    """Re-arm what ``record``'s turn left parked as awaiting its reply, before the reply is sent; never raises.

    A ``send`` record, a record of no turn and a record whose reply is another record's arm nothing. A
    failure is logged and counted, never raised past the record write: the rows stay parked and the
    reply's landing settles them.
    """
    turn_id = turn_id_of(record)
    if record.origin == "send" or turn_id is None or _reply_is_anothers(record):
        return
    try:
        await rearm_outcome_writes(turn_id)
    except Exception:
        logger.error(
            "conversations: the state writes turn %s held before it parked were not re-armed before its reply; "
            "they stay parked until the reply lands",
            turn_id,
            exc_info=True,
        )


async def settle_outcome_writes(record: ConversationRecord) -> None:
    """Release or finish what ``record``'s turn held for its reply's outcome; a failure is logged, never raised.

    A raise here would abort the landing writer's own follow-up steps, which do not depend on the
    states side; what the turn held stays listed as awaiting its outcome, and every drain on its
    subjects names it, where an operator discards it.
    """
    turn_id = turn_id_of(record)
    if record.origin == "send" or turn_id is None or record.delivery_status is DeliveryStatus.SHED:
        return
    try:
        if _reply_is_anothers(record):
            parked = await park_outcome_writes(turn_id)
            if parked:
                logger.info(
                    "conversations: the reply of turn %s is a later record's; the %d set(s) of state writes it held "
                    "wait for that reply",
                    turn_id,
                    parked,
                )
        elif _landed_without_reply(record):
            unmade = await finish_outcome_writes_unmade(turn_id)
            if unmade:
                logger.info(
                    "conversations: turn %s landed without its reply (status %r, answer %r); the %d set(s) of "
                    "state writes it held for the reply's outcome are finished unmade",
                    turn_id,
                    record.delivery_status.value,
                    record.answer_status,
                    unmade,
                )
        else:
            await release_outcome_writes(turn_id, _first_announced(record))
    except Exception:
        logger.error(
            "conversations: the state writes turn %s held for its reply's outcome were not settled on its landing in "
            "%r (first announced %r)",
            turn_id,
            record.delivery_status.value,
            record.first_announced_status and record.first_announced_status.value,
            exc_info=True,
        )


async def settle_replied_turn_writes(
    turn_id: str, read_replies: Callable[[], Awaitable[list[ConversationRecord]]]
) -> None:
    """Settle what ``turn_id`` held after its replies were sent, as ``read_replies`` reads them (oldest first).

    Released with the first announced status of the oldest reply that landed in one; left to the first landing where
    none has landed yet; finished unmade where the turn sent no reply: the participant never read one. A failure, the
    read's included, is logged and never raised: the rows stay listed as awaiting, as :func:`settle_outcome_writes`
    leaves them.
    """
    try:
        replies = await read_replies()
        if not replies:
            unmade = await finish_outcome_writes_unmade(turn_id)
            if unmade:
                logger.info(
                    "conversations: turn %s sent no reply; the %d set(s) of state writes it held for the reply's "
                    "outcome are finished unmade",
                    turn_id,
                    unmade,
                )
            return
        first = next((reply.first_announced_status for reply in replies if reply.first_announced_status), None)
        if first is not None:
            await release_outcome_writes(turn_id, first.value)
    except Exception:
        logger.error(
            "conversations: the state writes turn %s held after its replies were sent were not settled",
            turn_id,
            exc_info=True,
        )
