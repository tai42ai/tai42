"""Pending-question records: the plugin's one-shot hold per delivered question, and its end mark.

The record is the hold. The end mark is what the platform's settle leaves for a forward that claimed
the record before that settle and puts it back after it: it lives to the question's deadline.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from tai42_contract.channels import SettlementEnd, is_settlement_end
from tai42_kit.conversations.correlation_record import correlation_lifetime_seconds

from tai42_channel_web.store.connection import _as_str, _redis

if TYPE_CHECKING:
    from redis.asyncio.client import Pipeline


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
    is what bounds a visitor looping an answer whose forwards keep failing or being refused.
    """

    callback_url: str | None
    identity: str
    address: str
    timeout_at: datetime
    sensitive: bool
    restores: int = 0


def _question_key(interaction_id: str) -> str:
    return f"channel:web:question:{interaction_id}"


def question_end_key(interaction_id: str) -> str:
    """The key of ``interaction_id``'s end mark."""
    return f"channel:web:question-end:{interaction_id}"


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


def decode_question(raw: str | bytes | None) -> QuestionRecord | None:
    """The record a read of the record key returned; ``None`` when there is none."""
    return None if raw is None else _decode_record(raw)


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


def queue_question_get(pipe: Pipeline, interaction_id: str) -> None:
    """Queue the read of the pending record on ``pipe``; its result decodes with :func:`decode_question`."""
    pipe.get(_question_key(interaction_id))


def queue_question_end(pipe: Pipeline, interaction_id: str, end: SettlementEnd, timeout_at: datetime) -> None:
    """Queue on ``pipe`` the write of ``interaction_id``'s end mark, living to the question's deadline."""
    pipe.set(question_end_key(interaction_id), end, pxat=int(timeout_at.timestamp() * 1000))


def queue_question_end_get(pipe: Pipeline, interaction_id: str) -> None:
    """Queue the read of the end mark on ``pipe``; its result decodes with :func:`decode_question_end`."""
    pipe.get(question_end_key(interaction_id))


def decode_question_end(raw: str | bytes | None) -> SettlementEnd | None:
    """The end a read of the end mark returned; ``None`` when there is none."""
    if raw is None:
        return None
    end = _as_str(raw)
    if not is_settlement_end(end):
        raise ValueError(f"the question end mark holds no settlement end: {end!r}")
    return end


def queue_question_restore(pipe: Pipeline, interaction_id: str, record: QuestionRecord, seconds_left: int) -> str:
    """Queue on ``pipe`` a ``SET NX`` of the claimed ``record`` back, one more restore counted, for ``seconds_left``.

    Returns the value queued, so a refused ``SET NX`` can tell this restore's own earlier write from another record.
    """
    restored = _encode_record(replace(record, restores=record.restores + 1))
    pipe.set(_question_key(interaction_id), restored, nx=True, ex=seconds_left)
    return restored


async def read_question_raw(interaction_id: str) -> str | None:
    """The pending record's stored value as it is, undecoded; ``None`` when there is none."""
    async with _redis() as redis:
        raw = await redis.get(_question_key(interaction_id))
    return None if raw is None else _as_str(raw)
