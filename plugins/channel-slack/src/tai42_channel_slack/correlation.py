"""Plugin-owned stores over kit's pooled ``RedisClient``: what a question and an open form keep until they end.

* ``channel:slack:corr:<workspace id>:<channel>:<thread_ts>`` -> the shared correlation record of a question
  answered in its message's thread, the key of :func:`thread_key`. ``channel:slack:thread-of:<interaction_id>``
  names that key, so a question that ended elsewhere finds it.
* ``channel:slack:form:<interaction_id>`` -> a ``form`` question's record: the shared correlation record with
  the :class:`QuestionRecord`'s own fields beside it. Reserved before the send, so a quick tap finds it, and
  completed once the post answers.
* ``channel:slack:view:<view_id>`` -> one person's open form (:class:`ViewRecord`), a hash whose ``stage`` and
  ``paints`` are fields of their own: the stage is written outside the view's turn too, and an arriving act
  reads the paints. ``channel:slack:form-views:<interaction_id>`` is the set of the views open on a question.
* ``channel:slack:event:<event_id>`` -> the kit's inbound-delivery guard: a lease while the event is handled,
  ``done`` for ``dedupe_ttl`` once it was. The notice of a refused part of a message is guarded the same
  way, under ``<event_id>-<part>``.

Every record of a question lapses with the question's deadline.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from typing import Any, Literal, cast

from tai42_contract.app import tai42_app
from tai42_contract.channels import Correlation
from tai42_contract.interactions.models import AnswerMismatchPolicy, Wording
from tai42_kit.clients.impl.redis import KitAsyncRedis, RedisClient
from tai42_kit.conversations.inbound_claim import (
    DeliveryClaim,
    claim_inbound_delivery,
    settle_inbound_delivery,
)
from tai42_kit.conversations.pending_reply import (
    RedisCorrelationStore,
    decode_correlation_record,
    encode_correlation_record,
    reply_lifetime_seconds,
    reserve_pending_reply,
)

from tai42_channel_slack.settings import slack_redis_settings, slack_settings

_DEDUPE_KEY = "channel:slack:event:{event_id}"
_THREAD_OF_KEY = "channel:slack:thread-of:{interaction_id}"
_FORM_PREFIX = "channel:slack:form:"
_FORM_VIEWS_KEY = "channel:slack:form-views:{interaction_id}"
_VIEW_KEY = "channel:slack:view:{view_id}"

#: What a view draws: the form's fields, its review page, or one of the lines that end it.
Stage = Literal["fields", "review", "waiting", "sent", "unavailable"]

# KEYS = the question's record, the view's record, the question's views; ARGV = view id, record, stage, paints.
# Written only while the question stands, and lapsing with it.
_OPEN_VIEW_LUA = (
    "local left = redis.call('PTTL', KEYS[1]) "
    "if left <= 0 then return 0 end "
    "redis.call('HSET', KEYS[2], 'record', ARGV[2], 'stage', ARGV[3], 'paints', ARGV[4]) "
    "redis.call('PEXPIRE', KEYS[2], left) "
    "redis.call('SADD', KEYS[3], ARGV[1]) "
    "redis.call('PEXPIRE', KEYS[3], left) "
    "return 1"
)

# KEYS[1] = the view's record; ARGV = field, value, ... Written only while the record stands, its expiry kept.
_WRITE_VIEW_LUA = (
    "if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end redis.call('HSET', KEYS[1], unpack(ARGV)) return 1"
)


@dataclass(frozen=True)
class QuestionRecord:
    """A ``form`` question as it was asked; no entry a person makes writes it.

    ``time_zone`` is the question's own zone. ``conversation`` and ``thread_key`` are ``None`` until the
    post answers with them.
    """

    interaction_id: str
    question: str
    schema: dict[str, Any]
    pages: list[dict[str, Any]] | None
    reactions: dict[str, Any] | None
    wording: dict[str, Any] | None
    values: dict[str, Any]
    options: dict[str, Any]
    display: dict[str, Any]
    time_zone: str | None
    timeout_at: datetime
    conversation: str | None
    thread_key: str | None


@dataclass(frozen=True)
class ViewLine:
    """A line an act's outcome tells the person: ``text`` under ``field``, or over the form where it is ``None``.

    ``about`` is the field whose value the line is about; ``painted`` the paint that first drew it, ``None``
    until one did.
    """

    field: str | None
    text: str
    about: str | None
    painted: int | None


@dataclass(frozen=True)
class ViewRecord:
    """One person's open form, the one truth every paint of the view draws.

    ``workspace_id`` is the workspace whose bot opened the view and serves its acts, ``counts`` is
    each field's write count, ``time_zone`` the zone the form's moments are entered in, ``paints`` how many
    times the view was painted since its open, and ``form_wrote`` whether the form's logic wrote into the answer
    since the person last submitted the fields.
    """

    view_id: str
    workspace_id: str
    interaction_id: str
    stage: Stage
    values: dict[str, Any]
    options: dict[str, Any]
    display: dict[str, Any]
    lines: tuple[ViewLine, ...]
    counts: dict[str, int]
    time_zone: str | None
    paints: int
    form_wrote: bool = False


# The question's fields the correlation record beside them already holds, and the view's fields its hash keeps apart.
_CORRELATION_HOLDS = frozenset({"interaction_id", "wording", "timeout_at"})
_HASH_HOLDS = frozenset({"stage", "paints"})


def open_redis() -> AbstractAsyncContextManager[KitAsyncRedis]:
    """A pooled client on the channel's store."""
    return tai42_app.clients.client_ctx(RedisClient, slack_redis_settings())


def thread_key(workspace_id: str, channel: str, thread_ts: str) -> str:
    """The key a question's thread correlation is held under: a ``ts`` is unique in its conversation alone."""
    return f"{workspace_id}:{channel}:{thread_ts}"


def view_key(view_id: str) -> str:
    """The Redis key of the view record of ``view_id``."""
    return _VIEW_KEY.format(view_id=view_id)


class SlackFormCorrelationStore(RedisCorrelationStore):
    """The contract :class:`~tai42_contract.channels.CorrelationStore` over the form questions' records.

    The key is the interaction id. An answer the shared ladder accepts releases the question here, so the
    views open on it go with its record.
    """

    async def release_correlation(self, key: str) -> None:
        """Drop the question ``key`` names and every view open on it, idempotently.

        The record goes first, so no view opens after the views were read.
        """
        views_key = _FORM_VIEWS_KEY.format(interaction_id=key)
        async with open_redis() as redis:
            await redis.delete(_form_key(key))
            view_ids = await cast("Awaitable[set[str]]", redis.smembers(views_key))
            for view_id in view_ids:
                await redis.delete(view_key(view_id))
            await redis.delete(views_key)


# Module-level singletons: the stores are stateless, so one instance of each serves the
# deliver and inbound paths (the channel hands the matching one to the shared ladder).
slack_thread_correlation_store = RedisCorrelationStore("channel:slack:corr:", open_redis)
slack_form_correlation_store = SlackFormCorrelationStore(_FORM_PREFIX, open_redis)


async def store_correlation(
    key: str,
    callback_url: str,
    interaction_id: str,
    timeout_at: datetime,
    *,
    on_mismatch: AnswerMismatchPolicy = AnswerMismatchPolicy.RETRY,
    wording: Wording | None = None,
) -> None:
    """Hold the posted question's thread, ``key`` its :func:`thread_key`, until the question's deadline.

    ``on_mismatch`` and ``wording`` are the ask's digression policy and per-send catalogue, which the shared
    answer ladder reads off the record on a threaded reply. A spent deadline raises ``ChannelDeliveryError``
    (nothing written); a ``key`` already held raises
    :class:`~tai42_kit.conversations.pending_reply.PendingReplyExistsError` (the held record kept).
    """
    entry = Correlation(
        callback_url=callback_url,
        interaction_id=interaction_id,
        ttl_deadline=timeout_at,
        on_mismatch=on_mismatch,
        wording=wording,
    )
    async with open_redis() as redis:
        # Before the record it names, so a record that stands can always be found by its question.
        await redis.set(
            _THREAD_OF_KEY.format(interaction_id=interaction_id), key, ex=reply_lifetime_seconds(timeout_at)
        )
    await slack_thread_correlation_store.reserve(key, entry)


async def reserve_question(record: QuestionRecord, entry: Correlation) -> None:
    """Hold a form question's record until its deadline, before its message is sent.

    The id, the wording and the deadline are kept as ``entry``'s. A spent deadline raises
    ``ChannelDeliveryError``; a record already held for the interaction raises
    :class:`~tai42_kit.conversations.pending_reply.PendingReplyExistsError`.
    """
    async with open_redis() as redis:
        await reserve_pending_reply(
            redis, _form_key(record.interaction_id), entry, extras=_fields_of(record, but=_CORRELATION_HOLDS)
        )


async def complete_question(interaction_id: str, *, conversation: str, thread_key: str) -> None:
    """Write where the question was posted on its record; a question that ended meanwhile is not written back."""
    key = _form_key(interaction_id)
    async with open_redis() as redis:
        raw = await cast("Awaitable[str | None]", redis.get(key))
        if raw is None:
            return
        entry, extras = decode_correlation_record(raw)
        posted = {**extras, "conversation": conversation, "thread_key": thread_key}
        await redis.set(key, encode_correlation_record(entry, posted), xx=True, keepttl=True)


async def get_question(interaction_id: str) -> QuestionRecord | None:
    """The form question's record, or ``None`` once it ended or lapsed."""
    async with open_redis() as redis:
        raw = await cast("Awaitable[str | None]", redis.get(_form_key(interaction_id)))
    if raw is None:
        return None
    entry, extras = decode_correlation_record(raw)
    wording = entry.wording.model_dump(mode="json", exclude_none=True) if entry.wording is not None else None
    return QuestionRecord(interaction_id=entry.interaction_id, wording=wording, timeout_at=entry.ttl_deadline, **extras)


async def open_view(record: ViewRecord) -> None:
    """Hold a view just opened until its question ends; nothing is held where the question already ended."""
    async with open_redis() as redis:
        await cast(
            "Awaitable[int]",
            redis.eval(
                _OPEN_VIEW_LUA,
                3,
                _form_key(record.interaction_id),
                view_key(record.view_id),
                _FORM_VIEWS_KEY.format(interaction_id=record.interaction_id),
                record.view_id,
                _encode_view(record),
                record.stage,
                str(record.paints),
            ),
        )


async def get_view(view_id: str) -> ViewRecord | None:
    """The view's record, or ``None`` once its question ended or lapsed."""
    async with open_redis() as redis:
        held = await cast("Awaitable[dict[str, str]]", redis.hgetall(view_key(view_id)))
    if not held:
        return None
    kept = json.loads(held["record"])
    lines = tuple(ViewLine(**line) for line in kept.pop("lines"))
    return ViewRecord(**kept, lines=lines, stage=cast("Stage", held["stage"]), paints=int(held["paints"]))


async def save_view(record: ViewRecord, *, stage: Stage | None = None) -> bool:
    """Write ``record`` over the view's; ``False``, nothing written, where that record is gone.

    ``record.stage`` is never written: only a ``stage`` given is, so an act that changes no stage keeps one
    written meanwhile.
    """
    written = ["record", _encode_view(record), "paints", str(record.paints)]
    if stage is not None:
        written += ["stage", stage]
    return await _write_view(record.view_id, written)


async def mark_waiting(view_id: str) -> None:
    """Write the stage ``waiting`` alone, outside the view's turn; a view whose record is gone stays gone."""
    await _write_view(view_id, ["stage", "waiting"])


async def release_question(interaction_id: str) -> None:
    """Drop everything kept for the question, idempotently: its record, the views open on it, its thread's key.

    The thread's correlation goes only while it is still held for this question.
    """
    await slack_form_correlation_store.release_correlation(interaction_id)
    thread_of = _THREAD_OF_KEY.format(interaction_id=interaction_id)
    async with open_redis() as redis:
        key = await cast("Awaitable[str | None]", redis.get(thread_of))
    if key is None:
        return
    await slack_thread_correlation_store.release_for(key, interaction_id)
    async with open_redis() as redis:
        await redis.delete(thread_of)


async def claim_delivery(delivery_id: str) -> DeliveryClaim | None:
    """Lease ``delivery_id`` (an event id, or an event's per-file key) before handling it.

    ``None`` = already handled; ``DeliveryInFlightError`` = another delivery is handling it now.
    """
    async with open_redis() as redis:
        return await claim_inbound_delivery(redis, _DEDUPE_KEY.format(event_id=delivery_id))


def settle_delivery(claim: DeliveryClaim) -> AbstractAsyncContextManager[None]:
    """Mark ``claim`` handled for ``dedupe_ttl`` when the block returns; release it when the block raises."""
    return settle_inbound_delivery(open_redis, claim, window_seconds=slack_settings().dedupe_ttl)


def _form_key(interaction_id: str) -> str:
    return f"{_FORM_PREFIX}{interaction_id}"


def _fields_of(record: QuestionRecord | ViewRecord, *, but: frozenset[str]) -> dict[str, Any]:
    return {field.name: getattr(record, field.name) for field in fields(record) if field.name not in but}


def _encode_view(record: ViewRecord) -> str:
    kept = _fields_of(record, but=_HASH_HOLDS)
    return json.dumps({**kept, "lines": [asdict(line) for line in record.lines]})


async def _write_view(view_id: str, written: list[str]) -> bool:
    async with open_redis() as redis:
        return bool(await cast("Awaitable[int]", redis.eval(_WRITE_VIEW_LUA, 1, view_key(view_id), *written)))
