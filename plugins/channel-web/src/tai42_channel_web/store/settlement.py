"""A question's settle: its pending record claimed and its end frame appended in one transaction."""

from __future__ import annotations

from redis.exceptions import WatchError

from tai42_channel_web.store.connection import _redis
from tai42_channel_web.store.questions import QuestionRecord, peek_question, queue_question_claim, watch_question
from tai42_channel_web.store.transcript import queue_settled, transcript_order


async def settle_question(interaction_id: str, end: str) -> QuestionRecord | None:
    """Claim ``interaction_id``'s pending record and append its ``chat.settled`` frame; the record claimed.

    ``None`` when nothing is held, found by one plain read: a record is reserved at delivery, before
    any end, so none appears after it. A held record's read, frame and claim are one WATCH/MULTI
    transaction under the pair's ``transcript_order``: a fault leaves the record for a retry, and
    a claim another door takes before the ``EXEC`` aborts it, the re-read then finding nothing.
    """
    if await peek_question(interaction_id) is None:
        return None
    async with _redis() as redis, redis.pipeline() as pipe:
        while True:
            try:
                record = await watch_question(pipe, interaction_id)
                if record is None:
                    return None
                async with transcript_order(record.identity, record.address):
                    pipe.multi()
                    queue_settled(pipe, record.identity, record.address, interaction_id, end)
                    queue_question_claim(pipe, interaction_id)
                    await pipe.execute()
            except WatchError:
                continue
            return record
