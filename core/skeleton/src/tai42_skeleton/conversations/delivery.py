"""The delivery executor — sends a produced answer back and drives its record terminal, exactly once.

A channel door chunks the answer through the channel's ``notify`` (:mod:`.delivery_channel`);
the api door POSTs it under an HMAC signature or serves a poll-only row (:mod:`.delivery_api`).
Every send is guarded by an atomic per-record leased claim. This module owns the per-record
entrypoint (:func:`deliver`), the out-of-band receipt sink, task spawning, and the two
boot/recovery operations (:func:`redrive_pending`, :func:`sweep_stalled_deliveries`) that
re-drive individual stranded records; the process-wide periodic task that invokes them lives in
:mod:`.delivery_sweep`.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from tai42_contract.app import tai42_app
from tai42_contract.conversations import DeliveryReceipt, conversation_door_kind, door_channel

from tai42_skeleton.app.root_task import spawn_root_task
from tai42_skeleton.channels.send_receipts import record_send_receipt
from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.channel_refusal import notice_due, notify_refusal
from tai42_skeleton.conversations.delivery_api import _deliver_api, _post_callback
from tai42_skeleton.conversations.delivery_channel import _deliver_channel, _index_accepted
from tai42_skeleton.conversations.ledger import LedgerInconsistentError
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus, SentMessage
from tai42_skeleton.conversations.record_send import send_placement_warning
from tai42_skeleton.conversations.settings import ConversationsSettings

if TYPE_CHECKING:
    from tai42_skeleton.conversations.records import ConversationRecordStore

logger = logging.getLogger(__name__)

# Signed api-door callback signature prefix: ``sha256=<hex digest>``.
_SIGNATURE_PREFIX = "sha256="

# Strong references to in-flight delivery / grace tasks so they are not GC'd mid-flight.
_DELIVERY_TASKS: set[asyncio.Task[None]] = set()


def _sign(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"{_SIGNATURE_PREFIX}{digest}"


def _backoff_seconds(settings: ConversationsSettings, attempt: int) -> float:
    """Exponential backoff for retry ``attempt`` (1-based).

    ``base * 2**(attempt-1)`` capped at the configured maximum.
    """
    raw = settings.delivery_backoff_base_seconds * (2 ** (attempt - 1))
    return min(raw, settings.delivery_backoff_max_seconds)


def split_message(text: str, max_chars: int) -> list[str]:
    """Split ``text`` into ordered chunks of at most ``max_chars``.

    Breaks at the last newline or space in the window when there is one. The
    concatenation of the chunks is exactly ``text`` — nothing is dropped or reordered.
    """
    if max_chars <= 0:
        raise ValueError(f"max_chars must be positive, got {max_chars}")
    if len(text) <= max_chars:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_chars:
        window = remaining[:max_chars]
        cut = max(window.rfind("\n"), window.rfind(" "))
        # Hard-cut when a whitespace break would leave an empty head, so a run of
        # non-breakable characters still makes progress.
        if cut <= 0:
            cut = max_chars
        chunks.append(remaining[:cut])
        remaining = remaining[cut:]
    if remaining:
        chunks.append(remaining)
    return chunks


# -- one-record delivery -----------------------------------------------------


async def deliver(message_id: str) -> bool:
    """Drive one record's delivery to a terminal or provisional state, exactly once.

    Takes the atomic claim FIRST, so a record already terminal, gone, or under another
    worker's live lease is left untouched. A record still at intake carries no answer and
    refuses loudly. Returns ``False`` only where the record was found gone before anything of
    it was sent; a record gone later, its send begun, is ``True``.
    """
    store = get_conversations_manager().records
    token = uuid4().hex
    claimed = await store.claim_delivery(message_id, time.time(), token, store.settings.delivery_claim_lease_seconds)
    if claimed == -2:
        raise RuntimeError(
            f"conversation record {message_id!r} is still at intake and carries no answer; the delivery machine "
            "must not be driven on it"
        )
    if claimed != 1:
        # Not an error: terminal, gone, or held by another worker's live lease.
        logger.debug("conversations: record %s was not claimed for delivery (claim returned %d)", message_id, claimed)
        return claimed != -1
    record = await store.get_record(message_id)
    if record is None:
        # Deleted between the claim and this re-read.
        return False
    if record.delivery_status is not DeliveryStatus.PENDING_DELIVERY:
        # The claim admits only pending_delivery; a provisional record is fully sent and
        # awaits a receipt. Reaching here means the claim and this guard disagree.
        raise RuntimeError(
            f"conversation record {message_id!r} is {record.delivery_status.value}, not pending_delivery, after "
            "winning the delivery claim; the delivery machine must not re-send it"
        )
    if record.attempts > 0:
        # Earlier attempts on a non-terminal record: this claim is a takeover.
        logger.info(
            "conversations: re-driving record %s (door=%s) after %d unfinished attempt(s)",
            record.message_id,
            record.door,
            record.attempts,
        )
    if record.attempts >= store.settings.delivery_max_attempts:
        # Attempts spent without a terminal state: fail it so the sweep stops re-driving it, keeping
        # the parts a channel send already got accepted.
        outcome = await store.mark_failed(
            record.message_id,
            record.attempts,
            time.time(),
            token,
            sends=await _ledgered_sends(store, record),
        )
        logger.error(
            "conversations: record %s exhausted %d delivery attempt(s) without a terminal outcome "
            "(failed write returned %d)",
            record.message_id,
            record.attempts,
            outcome.code,
        )
        channel_name = door_channel(record.door)
        if channel_name is not None and notice_due(outcome, refused=False):
            await notify_refusal(store, record, tai42_app.channels.get(channel_name))
        return True
    if conversation_door_kind(record.door) == "channel":
        return await _deliver_channel(store, record, token)
    return await _deliver_api(store, record, token)


async def _ledgered_sends(store: ConversationRecordStore, record: ConversationRecord) -> list[SentMessage]:
    """The parts a channel record's ledger holds as accepted, their ids indexed; none for an api record.

    A ledger that cannot describe its chunks is logged at ERROR and keeps no part: the record is
    being failed either way.
    """
    channel_name = door_channel(record.door)
    if channel_name is None:
        return []
    try:
        sent = await get_conversations_manager().send_ledger.sent_chunks(record.message_id)
    except LedgerInconsistentError:
        logger.error(
            "conversations: the send ledger of record %s is inconsistent; the record is failed without its sent parts",
            record.message_id,
            exc_info=True,
        )
        return []
    return await _index_accepted(store, record, channel_name, sent)


async def _confirm_after_grace(message_id: str, grace_seconds: float) -> None:
    """Confirm a still-``provisional`` record ``delivered`` once its grace window elapses.

    The atomic confirmation is a no-op on a record a receipt already made terminal.
    """
    await asyncio.sleep(grace_seconds)
    await get_conversations_manager().records.confirm_after_grace(message_id, time.time())


# -- out-of-band receipt sink ------------------------------------------------


def _log_receipt(message_id: str, provider_message_id: str, status: DeliveryReceipt, outcome: int, errors: Any) -> None:
    """The line a receipt's ``ingest_receipt`` outcome calls for, where it calls for one."""
    if outcome == 2 and status is DeliveryReceipt.DELIVERED:
        logger.info(
            "conversations: delivery receipt delivered for message %r of record %s recorded; the record is delivered "
            "once every message it sent is reported, or by the grace",
            provider_message_id,
            message_id,
        )
    elif outcome == 2:
        logger.error(
            "conversations: the channel reported message %r of record %s FAILED (%r); the record ends failed when "
            "its send completes and counts that message",
            provider_message_id,
            message_id,
            errors,
        )
    elif outcome == 4:
        logger.warning(
            "conversations: delivery receipt %s for message %r of record %s recorded; the record's sends do not count "
            "that message (sent after its worker lost the delivery lease), so it decides nothing",
            status.value,
            provider_message_id,
            message_id,
        )
    elif outcome == -2:
        logger.error(
            "conversations: delivery receipt %s for message %r of record %s conflicts with what stands — the record's "
            "settled outcome, or the message's first report; what stands is kept, on the record and on the message's "
            "flag alike",
            status.value,
            provider_message_id,
            message_id,
        )
    elif outcome == 1 and status is DeliveryReceipt.FAILED:
        logger.error(
            "conversations: the channel reported message %r of record %s FAILED (%r); the record ends failed",
            provider_message_id,
            message_id,
            errors,
        )


async def record_delivery_status(
    channel: str, provider_message_id: str, status: DeliveryReceipt, *, errors: Any = None
) -> None:
    """Ingest a channel's out-of-band receipt for an outbound message.

    Resolves ``provider_message_id`` through the outbound reverse index and records the receipt on
    its record atomically, under that message. A receipt that does not decide the record yet — its
    send is still in flight, or other messages are unreported — is recorded and acked. A ``FAILED``
    one that ends the record sends the participant the could-not-deliver notice where one is due
    (:func:`~tai42_skeleton.conversations.channel_refusal.notify_refusal`) in a detached delivery
    task; the door answers once the receipt is recorded. One landing during the send is told by the
    settle of that send, after the answer's last message. A receipt for a message the record's
    ``sends`` does not name decides nothing. Raises when the id maps to no record (unknown or
    already swept), and when it resolves to a record in a state that never sent an answer — a
    programmer error, since such a record carries no outbound id to resolve.

    A receipt for a ``notify_user`` send record also reaches that send's trace, as the
    ``delivery_receipt`` event carrying ``errors`` (the provider's error detail).

    First of all the receipt is flagged by its channel and id, before anything resolves the id, so
    a send holding for this message's delivery is released on any process even when the id is not
    yet indexed or names no record. The flag lives the answer retention, so a worker that resumes the
    send after the delivery claim lapsed reads it as the uninterrupted send would.
    """
    store = get_conversations_manager().records
    await store.signal_receipt(channel, provider_message_id, status, errors)
    message_id = await store.resolve_outbound(channel, provider_message_id)
    if message_id is None:
        raise LookupError(
            f"conversations: delivery receipt names outbound id {provider_message_id!r} on channel {channel!r} "
            "that maps to no answer record"
        )
    outcome = await store.ingest_receipt(message_id, provider_message_id, status, time.time())
    if outcome == -1:
        raise LookupError(
            f"conversations: outbound id {provider_message_id!r} resolved to record {message_id} which no longer exists"
        )
    record = await store.get_record(message_id)
    if record is not None and record.sent_by == "notify":
        await record_send_receipt(channel, provider_message_id, status, errors=errors)
    if outcome == -3:
        raise RuntimeError(
            f"conversations: delivery receipt {status.value} for outbound id {provider_message_id!r} resolved to "
            f"record {message_id}, which is in a state that never sent an answer"
        )
    _log_receipt(message_id, provider_message_id, status, outcome, errors)
    if outcome == 1 and status is DeliveryReceipt.FAILED:
        if record is None:
            logger.error(
                "conversations: record %s ended failed by the channel's receipt for message %r but does not read; its "
                "could-not-deliver notice is not sent",
                message_id,
                provider_message_id,
            )
            return
        _spawn(notify_refusal(store, record, tai42_app.channels.get(channel)))


async def mark_wait_delivered(message_id: str) -> bool:
    """Confirm a record ``delivered`` because the API door's sync wait returned its answer.

    No callback is POSTed. Takes the same atomic claim a background delivery would, so
    only one of the two paths delivers. Returns ``True`` when this call is that one.
    """
    store = get_conversations_manager().records
    token = uuid4().hex
    claimed = await store.claim_delivery(message_id, time.time(), token, store.settings.delivery_claim_lease_seconds)
    if claimed != 1:
        return False
    outcome = await store.mark_delivered(message_id, [], await store.bump_attempt(message_id), time.time(), token)
    return outcome == 1


# -- boot re-drive + per-record stall recovery -------------------------------


async def redrive_pending() -> None:
    """Resume on boot what a stopped process left unfinished.

    Re-deliver a ``pending_delivery`` record minted more than a delivery lease ago through the
    exactly-once claim (a younger one is its minting worker's, and a later sweep's where that
    worker died), confirm a ``provisional`` one past its grace, and reschedule the fallback
    confirmation for one still inside it. Only boot can rebuild the in-process grace timers lost with
    the previous process, so the rescheduling lives here and not in the periodic sweep.
    A send record left ``sending`` past its settle deadline is settled, never re-sent.
    """
    store = get_conversations_manager().records
    await _settle_stranded_sends(store)
    now = time.time()
    for work in await store.pending_work(due_only=False):
        if work.delivery_status is DeliveryStatus.PENDING_DELIVERY:
            _spawn(deliver(work.message_id))
        elif work.delivery_status is DeliveryStatus.PROVISIONAL:
            if work.grace_deadline is not None and now >= work.grace_deadline:
                await store.confirm_after_grace(work.message_id, now)
            elif work.grace_deadline is not None:
                _spawn(_confirm_after_grace(work.message_id, work.grace_deadline - now))
            else:
                _spawn(_confirm_after_grace(work.message_id, store.settings.delivery_grace_seconds))


async def sweep_stalled_deliveries() -> None:
    """One pass over the records a dead worker could have stranded.

    A ``pending_delivery`` record is re-driven only once it was minted more than a delivery lease
    ago: a younger one is its minting worker's to claim and send. The exactly-once claim is itself
    the lease-expiry test, so one under a live claim is left to its holder. A ``provisional``
    record past its grace is confirmed here because the in-process fallback confirmation
    died with the worker that scheduled it. A send record left ``sending`` past its settle
    deadline is settled, never re-sent.
    """
    store = get_conversations_manager().records
    await _settle_stranded_sends(store)
    now = time.time()
    for work in await store.pending_work(due_only=True):
        if work.delivery_status is DeliveryStatus.PENDING_DELIVERY:
            _spawn(deliver(work.message_id))
        elif (
            work.delivery_status is DeliveryStatus.PROVISIONAL
            and work.grace_deadline is not None
            and now >= work.grace_deadline
        ):
            await store.confirm_after_grace(work.message_id, now)


async def _settle_stranded_sends(store: ConversationRecordStore) -> None:
    """End every send record a stopped process left ``sending`` past its settle deadline as ``outcome_unknown``.

    Each is logged at WARNING; a record its placement step removed or found gone is logged with
    that step's WARNING instead.
    """
    for settled in await store.settle_due_sends():
        record, placement = settled.record, settled.placement
        if placement.code == -2:
            continue
        warning = send_placement_warning(record, placement)
        if placement.code == -1 and warning is not None:
            logger.warning("conversations: %s", warning)
            continue
        logger.warning(
            "conversations: send record %s on %s to %s was sent, outcome unknown: the process stopped before the "
            "medium answered; not re-sent",
            record.message_id,
            door_channel(record.door),
            record.client_address,
        )
        if warning is not None:
            logger.warning("conversations: %s", warning)


# -- task spawning -----------------------------------------------------------


def spawn_delivery(message_id: str) -> None:
    """Spawn the background delivery of an already-persisted record (fire-and-forget)."""
    _spawn(deliver(message_id))


def _spawn(coro) -> None:
    task = spawn_root_task(coro)
    _DELIVERY_TASKS.add(task)
    task.add_done_callback(_on_task_done)


def _on_task_done(task: asyncio.Task[None]) -> None:
    _DELIVERY_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("conversations: delivery task failed", exc_info=exc)


__all__ = [
    "_post_callback",
    "deliver",
    "get_conversations_manager",
    "mark_wait_delivered",
    "record_delivery_status",
    "redrive_pending",
    "spawn_delivery",
    "split_message",
    "sweep_stalled_deliveries",
    "tai42_app",
]
