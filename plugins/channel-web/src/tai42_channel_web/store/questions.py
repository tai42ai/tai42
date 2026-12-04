"""Pending-question records: the plugin's one-shot hold per delivered question."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from tai42_kit.conversations.correlation_record import correlation_lifetime_seconds, remaining_lifetime_seconds

from tai42_channel_web.store.connection import _redis

if TYPE_CHECKING:
    from redis.asyncio.client import Pipeline

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class QuestionRecord:
    """A pending web question: the plugin's hold on it, claimed once — by its own forward or by its settle.

    ``callback_url`` is the callback door to forward the answer to, ``None`` for an ``external``
    question, which is completed at its own page and never forwarded through this plugin's doors.
    ``identity`` and ``address`` are the transcript pair the question's end frame is appended to.

    ``sensitive`` is the question's own flag that its answer body must not be persisted: the
    ``chat.answered`` frame of a sensitive question records that it was answered and carries no
    answer.

    ``restores`` counts how often a failed forward has already put this record back.
    It rides the record itself so the count expires exactly with the question, and it
    is what bounds a visitor looping an answer the callback door keeps refusing.
    """

    callback_url: str | None
    identity: str
    address: str
    timeout_at: datetime
    sensitive: bool
    restores: int = 0


def _question_key(interaction_id: str) -> str:
    return f"channel:web:question:{interaction_id}"


def _encode_record(record: QuestionRecord) -> str:
    return json.dumps(
        {
            "callback_url": record.callback_url,
            "identity": record.identity,
            "address": record.address,
            "timeout_at": record.timeout_at.astimezone(UTC).isoformat(),
            "sensitive": record.sensitive,
            "restores": record.restores,
        }
    )


def _decode_record(raw: str | bytes) -> QuestionRecord:
    data = json.loads(raw)
    return QuestionRecord(
        callback_url=data["callback_url"],
        identity=data["identity"],
        address=data["address"],
        timeout_at=datetime.fromisoformat(data["timeout_at"]),
        sensitive=data["sensitive"],
        restores=data["restores"],
    )


async def reserve_question(interaction_id: str, record: QuestionRecord) -> None:
    """Store the pending-question record with a TTL of the remaining answer budget."""
    ttl = correlation_lifetime_seconds(record.timeout_at)
    async with _redis() as redis:
        await redis.set(_question_key(interaction_id), _encode_record(record), ex=ttl)


async def release_question(interaction_id: str) -> None:
    """Drop a reservation (the transcript append failed — the human never saw it)."""
    async with _redis() as redis:
        await redis.delete(_question_key(interaction_id))


async def peek_question(interaction_id: str) -> QuestionRecord | None:
    """Read the pending record WITHOUT claiming it.

    Lets the answer door refuse a question belonging to another conversation before the destructive
    ``GETDEL``.
    """
    async with _redis() as redis:
        raw = await redis.get(_question_key(interaction_id))
    if raw is None:
        return None
    return _decode_record(raw)


async def claim_question(interaction_id: str) -> QuestionRecord | None:
    """Atomically claim-and-remove the pending record; ``None`` when there is none.

    Uses ``GETDEL`` — a concurrent duplicate answer POST gets ``None``.
    """
    async with _redis() as redis:
        raw = await redis.getdel(_question_key(interaction_id))
    if raw is None:
        return None
    return _decode_record(raw)


async def watch_question(pipe: Pipeline, interaction_id: str) -> QuestionRecord | None:
    """WATCH the pending record on ``pipe`` and read it; ``None`` when there is none.

    A claim another door takes before ``pipe``'s ``EXEC`` fails that transaction.
    """
    key = _question_key(interaction_id)
    await pipe.watch(key)
    raw = await pipe.get(key)
    if raw is None:
        return None
    return _decode_record(raw)


def queue_question_claim(pipe: Pipeline, interaction_id: str) -> None:
    """Queue the removal of the pending record on ``pipe``'s transaction."""
    pipe.delete(_question_key(interaction_id))


async def restore_question(interaction_id: str, record: QuestionRecord, max_restores: int) -> bool:
    """Put a claimed record back with its remaining TTL after a failed forward, reporting if it is answerable.

    A ``SET NX``: if a NEW question reserved the id in the gap it is not clobbered
    (refused with a loud log); a record past its deadline is not restored.

    ``max_restores`` bounds the loop: every restore is one more forward a visitor can
    make the server pay for, and the callback door's own rate limit is keyed on this
    server's egress IP and shared with every other channel. Past the cap the record
    stays dropped — loudly — and the interaction resolves by its own timeout.
    """
    if record.restores >= max_restores:
        logger.error(
            "not restoring the pending question %s: its answer has already been refused %d times "
            "(cap %d); the question is dropped and will resolve by its own timeout",
            interaction_id,
            record.restores,
            max_restores,
        )
        return False
    remaining = remaining_lifetime_seconds(record.timeout_at)
    if remaining <= 0:
        return False
    restored = replace(record, restores=record.restores + 1)
    async with _redis() as redis:
        stored = await redis.set(_question_key(interaction_id), _encode_record(restored), nx=True, ex=remaining)
    if not stored:
        logger.error(
            "could not restore the pending question %s: a new reservation has since taken the id; "
            "the old ask will resolve by its own timeout",
            interaction_id,
        )
        return False
    return True
