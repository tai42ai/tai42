"""Make a stored failed turn visible to an operator: the ERROR log and the platform event.

Every door that ends a turn in failure writes its record through one of three writes — a live
turn's transition out of intake, a stranded turn's re-drive, a parked turn's completion mint —
and each calls :func:`announce_failed_turn` once that write has landed, so nothing here names an
outcome that was not stored. The transition and the re-drive are guarded and return before the
call when they lose their guard; the mint dedupes by a read before its write, so two deliveries
racing one completion id can each write and announce.

A session's failed reply is no failed turn: it is never announced, and only the ERROR log of a failure
that sends no line (:func:`log_failure_without_line`) speaks of it, once its record is written.
"""

from __future__ import annotations

import logging

from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.hooks.platform_events import emit_platform_event

logger = logging.getLogger("tai42_skeleton.conversations.turn")

__all__ = ["TURN_FAILED_EVENT_TOPIC", "announce_failed_turn", "log_failure_without_line"]

# The platform-event topic emitted once for every failed conversation turn, message and event
# alike, whether or not the participant is sent a line. Core states the fact; a deployment wires a
# hook on this topic to decide what an operator sees. It rides alongside the record's ``error``
# outcome and the ERROR log, never replacing them.
TURN_FAILED_EVENT_TOPIC = "conversations_turn_failed"


async def announce_failed_turn(record: ConversationRecord) -> None:
    """Log and event ``record`` when its stored outcome is a failed turn; a no-op for any other outcome.

    The log is :func:`log_failure_without_line`'s; every failure, whether or not it delivers a line,
    emits :data:`TURN_FAILED_EVENT_TOPIC` once.
    """
    if record.answer_status != "error":
        return
    log_failure_without_line(record, failed=f"the {record.inbound_kind} turn {record.message_id}")
    await _emit_turn_failed(record)


def log_failure_without_line(record: ConversationRecord, *, failed: str) -> None:
    """Log ``record`` at ERROR when its stored outcome is a failure that sends no line; a no-op for any other outcome.

    Such a failure reaches no one through the conversation, so it is logged with its record, its route
    and its detail, or its kind alone where no reply could be made of the run's result: that detail can
    quote the result. A failure that delivers a line was logged where it happened. ``failed`` names what
    the record is the failure of, its id included.
    """
    if record.answer_status != "error" or record.answer is not None:
        return
    logger.error(
        "conversations: %s on route %r failed and owes the participant no line; nothing is sent to them and the "
        "record carries the error: %s",
        failed,
        record.route_name,
        record.failure_kind if record.failure_kind == "reply_failed" else record.error,
    )


async def _emit_turn_failed(record: ConversationRecord) -> None:
    """Emit ``conversations_turn_failed`` for ``record``'s failed turn.

    The payload names the record (``message_id``) and where it sits (thread, route, door — a channel turn's
    channel named in it — participant address), who sent the turn (``inbound_kind``) and the failure detail the record
    keeps in ``error``, with the kind of the failure as its maker stated it (``failure_kind``) — never the
    inbound content. Best-effort: a hooks-manager failure is logged and swallowed so the event never changes the
    turn's stored outcome or its delivery.
    """
    payload = {
        "message_id": record.message_id,
        "thread_id": record.thread_id,
        "route_name": record.route_name,
        "door": record.door,
        "client_address": record.client_address,
        "inbound_kind": record.inbound_kind,
        "error": record.error,
        "failure_kind": record.failure_kind,
    }
    await emit_platform_event(
        TURN_FAILED_EVENT_TOPIC,
        payload,
        failure_desc=f"for the failed turn {record.message_id} on route {record.route_name!r}",
    )
