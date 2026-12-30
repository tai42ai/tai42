"""A question's end meeting its record: the platform's settle and the restore after a lost claim.

Both write first and read the other's write after, on one Redis: the settle writes the end mark, then
reads the record; the restore writes the record back, then reads the end mark. So at least one of them
sees both, and whichever does settles the card through one transaction, which appends one frame.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from redis.exceptions import WatchError
from tai42_contract.channels import SettlementEnd
from tai42_kit.conversations.pending_reply import seconds_until

from tai42_channel_web.chat_settings import chat_settings
from tai42_channel_web.settings import WebSettings
from tai42_channel_web.store.connection import _redis
from tai42_channel_web.store.questions import (
    QuestionRecord,
    decode_question,
    decode_question_end,
    queue_question_claim,
    queue_question_end,
    queue_question_end_get,
    queue_question_get,
    queue_question_restore,
    read_question_raw,
    watch_question,
)
from tai42_channel_web.store.transcript import queue_settled, transcript_order

#: How a lost claim's restore ended: the record put back, nothing written past the deadline, or the
#: end the platform's settle left, with which the restore settled the card itself.
QuestionRestore = Literal["restored", "lapsed"] | SettlementEnd


async def settle_question(
    interaction_id: str, end: SettlementEnd, timeout_at: datetime, settings: WebSettings | None = None
) -> QuestionRecord | None:
    """Leave ``interaction_id``'s end, then claim its pending record and append its ``chat.settled`` frame.

    The end is written first and lives to the deadline ``timeout_at``, so an answer that claimed the
    record before this settle and puts it back after it finds the end and settles the card itself.
    ``None`` when nothing is held, read in the same round trip as the end's write. A held record's
    read, frame and claim are one WATCH/MULTI transaction under the pair's ``transcript_order``: a
    fault leaves the record for a retry, and a claim another door takes before the ``EXEC`` aborts
    it, the re-read then finding nothing. ``settings`` are the chat's; the record names the chat they
    are read of where the caller holds none.
    """
    async with _redis() as redis:
        async with redis.pipeline(transaction=False) as pipe:
            queue_question_end(pipe, interaction_id, end, timeout_at)
            queue_question_get(pipe, interaction_id)
            _, raw = await pipe.execute()
        held = decode_question(raw)
        if held is None:
            return None
        # Read once, ahead of the transaction and its retries.
        if settings is None:
            settings = await chat_settings(held.identity)
        async with redis.pipeline() as pipe:
            while True:
                try:
                    record = await watch_question(pipe, interaction_id)
                    if record is None:
                        return None
                    async with transcript_order(record.identity, record.address):
                        pipe.multi()
                        queue_settled(pipe, settings, record.identity, record.address, interaction_id, end)
                        queue_question_claim(pipe, interaction_id)
                        await pipe.execute()
                except WatchError:
                    continue
                return record


async def restore_question(interaction_id: str, record: QuestionRecord, settings: WebSettings) -> QuestionRestore:
    """Put an answer's claimed ``record`` back after the answer failed or was refused; how it ended.

    At or past the deadline nothing is written: the card lapses on its own clock. Otherwise the record
    goes back with ``SET NX`` and its remaining TTL, then the end mark is read: where the platform's
    settle ran during the claim, the card is settled with its end here. A refused ``SET NX`` that
    meets exactly the value this restore writes is its own batch sent again by the client's retry,
    and counts as put back, as does a record gone again by the time it is read (a settle or a duplicate
    answer claimed it). An interaction id is minted once, so any other record standing under it is a
    corrupt store and raises. ``settings`` are the chat's.
    """
    seconds_left = seconds_until(record.timeout_at)
    if seconds_left <= 0:
        return "lapsed"
    async with _redis() as redis, redis.pipeline(transaction=False) as pipe:
        restored = queue_question_restore(pipe, interaction_id, record, seconds_left)
        queue_question_end_get(pipe, interaction_id)
        stored, raw_end = await pipe.execute()
    if not stored and await read_question_raw(interaction_id) not in (restored, None):
        raise RuntimeError(
            f"the pending question {interaction_id} is already held while its answer's claim is being put back"
        )
    end = decode_question_end(raw_end)
    if end is None:
        return "restored"
    await settle_question(interaction_id, end, record.timeout_at, settings)
    return end
