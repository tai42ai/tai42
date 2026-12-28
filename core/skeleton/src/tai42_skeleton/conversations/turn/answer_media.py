"""The record of a run's answer written with the media it names claimed for it, or as the turn's error outcome.

A live turn's answer, a parked turn's late completion and a session's reply are written through the one rule: each
pending upload of the principal the run acts as becomes the record's before the record goes to delivery, so the
channel that fetches it is served it. An id the rule refuses makes the answer the turn's error outcome.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from tai42_contract.conversations import AnswerPart, ConversationRoute

from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.turn.message_media import claimed_message_media, named_media_ids, parts_media
from tai42_skeleton.conversations.turn.outcome import _FailedOutcome
from tai42_skeleton.conversations.turn.record import _outcome_record
from tai42_skeleton.conversations.turn.standing_locales import record_locales
from tai42_skeleton.interactions.media_claims import MediaRefusedError
from tai42_skeleton.runs.recorded_values import error_text

logger = logging.getLogger("tai42_skeleton.conversations.turn")


async def write_answer(
    record: ConversationRecord,
    route: ConversationRoute,
    write: Callable[[ConversationRecord], Awaitable[None]],
    *,
    principal: str | None,
    leading_parts: tuple[AnswerPart, ...] = (),
) -> ConversationRecord:
    """Write ``record`` through ``write``, the media its answer names claimed as ``principal``; the record written.

    Where a media is refused nothing is claimed, and ``record`` is written as the failed outcome of its turn on
    ``route``: the refusal its detail, ``leading_parts`` (an owed greeting the answer carried) still delivered.
    """
    media_ids = named_media_ids(parts_media(record.answer_parts))
    try:
        async with claimed_message_media(media_ids, message_id=record.message_id, principal=principal):
            await write(record)
    except MediaRefusedError as refusal:
        logger.warning(
            "conversations: the answer of record %s on route %r names a media it cannot take: %s",
            record.message_id,
            record.route_name,
            refusal,
        )
        refused = await _refused_answer(record, route, error_text(refusal), leading_parts)
        await write(refused)
        return refused
    return record


async def _refused_answer(
    record: ConversationRecord, route: ConversationRoute, error: str, leading_parts: tuple[AnswerPart, ...]
) -> ConversationRecord:
    target = None
    if record.target_kind is not None and record.target_name is not None:
        target = (record.target_kind, record.target_name)
    return _outcome_record(
        record,
        _FailedOutcome(error=error, reply=None, leading_parts=leading_parts, failure_kind="reply_failed"),
        route,
        locales=await record_locales(route, record),
        target_action=record.target_action,
        target=target,
        unseen_pending=record.unseen_pending,
    )


__all__ = ["write_answer"]
