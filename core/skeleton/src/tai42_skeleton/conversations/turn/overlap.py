"""The overlap chokepoint: the per-thread policy decision every message turn passes.

Every message turn reaches :func:`resolve_batch` after the FIFO lock is held and before its
target runs (``schedule.py`` ``_run_turn``, under ``run_reserved``) — the ONE place the route's
:class:`~tai42_contract.conversations.OverlapPolicy` is applied. It re-reads the lead, waits
out the settle window, gathers the followers accepted since the lead, merges them under
``deliver="all"``, and carries the records overtaken on the way to this batch. A
``running="cancel"`` tool turn additionally arms :func:`cancel_watch`, a task polling the shared
per-thread cancel marker that cancels the running turn in favour of a newer message. A session's message
is superseded only before its delivery (:func:`newer_message`); once delivered, a newer message
(:func:`until_newer_message`) stops its input on the session, so no session holds a superseded record's
message.

The policy governs participant MESSAGE turns only (:func:`is_message_turn`). An event turn is
excluded by kind at the gather and carries no marker. A pairing message is a turn of its own: it ends
the gather of the turn before it and carries no marker. The default policy
(``continue``/``one``/``0``) takes the fast path — a single-member batch with no gather, no marker,
no watcher — so every path stays byte-identical.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from tai42_contract.conversations import ConversationRoute, TurnSupersededError, conversation_door_kind
from tai42_contract.interactions import MediaItem
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.redis_key_text import redis_key_text
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn import record as record_module
from tai42_skeleton.utils.redis_typing import awaited

logger = logging.getLogger("tai42_skeleton.conversations.turn")


@dataclass(frozen=True)
class Batch:
    """The messages one turn carries, resolved at the chokepoint.

    ``lead`` is the message whose turn runs; ``members`` is the lead followed by the followers
    merged into it (just the lead under ``deliver="one"``), in acceptance order; ``superseded``
    is the earlier records overtaken on the way to this batch (empty under ``deliver="one"``), in
    acceptance order. The whole batch is bounded by the thread's FIFO depth.
    """

    lead: ConversationRecord
    members: list[ConversationRecord]
    superseded: list[ConversationRecord] = field(default_factory=list)

    @property
    def newest(self) -> tuple[float, str]:
        """The thread-index key of the batch's newest member — ``(created_at, message_id)``.

        The watcher cancels the turn only for a marker strictly greater than this, so a marker
        naming a member (or an older message) never cancels the batch that already carries it.
        """
        return max((member.created_at, member.message_id) for member in self.members)


def is_message_turn(record: ConversationRecord) -> bool:
    """Whether the overlap policy governs this record — a participant message turn.

    ``origin="client"`` and ``inbound_kind="message"``, and no pairing message: an event turn, an
    operator send and a pairing message are excluded, so none is merged, superseded, nor a canceller.
    The single predicate every overlap gate shares — the batch decision, the cancel marker and the
    cancel watcher — so no door can arm the policy for a turn it does not govern.
    """
    return record.origin == "client" and record.inbound_kind == "message" and not record.pairing


async def resolve_batch(route: ConversationRoute, intake: ConversationRecord) -> Batch | None:
    """The batch ``intake``'s turn carries, or ``None`` when the lead is no longer ``accepted``.

    Applies the overlap decision: re-read the lead (``None`` when an earlier merge/supersede already
    moved it off ``accepted`` — its task exits without a turn), wait out the settle window from
    the lead's acceptance, gather the followers accepted after it, merge them under
    ``deliver="all"`` up to the first pairing message (a follower already gone is skipped), and carry
    the records overtaken on the way to this batch. Under ``deliver="one"`` no follower is ever merged, so the
    lead is always still ``accepted`` and the batch is the lead alone.
    """
    policy = route.overlap
    store = cache.get_conversations_manager().records
    if not is_message_turn(intake):
        # An event turn, a pairing message (and any non-message turn) runs as its own turn: never merged,
        # never superseded, never a canceller. The single-member batch keeps the payload byte-identical.
        return Batch(lead=intake, members=[intake])
    if policy.deliver != "all":
        # No gather/merge/carry: the turn carries exactly the lead, and no follower is ever
        # merged, so the lead cannot have left ``accepted`` before its own turn.
        await _settle(policy, intake)
        return Batch(lead=intake, members=[intake])
    lead = await store.get_record(intake.message_id)
    if lead is None or lead.delivery_status is not DeliveryStatus.ACCEPTED:
        # An earlier decision merged or superseded this record; its turn does not run.
        return None
    await _settle(policy, lead)
    followers = await store.accepted_after(lead.route_name, lead.thread_id, lead.created_at)
    members = [lead]
    for follower in followers:
        if follower.pairing:
            # What was accepted after a pairing message rides no turn begun before it.
            break
        merged = record_module._merged_record(follower, lead.message_id)
        if await _persist_overlap(store, merged) == 1:
            members.append(follower)
        # A follower already off ``accepted`` (a race with its own turn or an earlier decision)
        # returns 0/-1 and is skipped: it is not this batch's to carry.
    superseded = await _gather_superseded(store, lead, {member.message_id for member in members})
    return Batch(lead=lead, members=members, superseded=superseded)


async def delivered_batch(route: ConversationRoute, lead: ConversationRecord) -> Batch:
    """The batch ``lead``'s delivered turn carries, read back from the thread where the turn runs past its delivery.

    Under ``deliver="all"`` a message turn's members are ``lead`` and the followers merged into it, and its superseded
    records those overtaken on the way to them, as :func:`resolve_batch` resolved them; otherwise the lead alone.
    """
    if route.overlap.deliver != "all" or not is_message_turn(lead):
        return Batch(lead=lead, members=[lead])
    store = cache.get_conversations_manager().records
    members = [lead, *await store.merged_into(lead)]
    superseded = await _gather_superseded(store, lead, {member.message_id for member in members})
    return Batch(lead=lead, members=members, superseded=superseded)


async def _settle(policy, lead: ConversationRecord) -> None:
    """Hold the turn until ``settle_seconds`` have passed since the lead was accepted.

    A fixed window from the lead's ``created_at`` (never sliding, so the wait is bounded and a
    stream cannot starve it); ``settle_seconds == 0`` waits not at all. The intake lease keeps
    refreshing during the wait (``schedule.py`` ``_IntakeLease`` is held across this call).
    """
    if policy.settle_seconds == 0:
        return
    remaining = policy.settle_seconds - (time.time() - lead.created_at)
    if remaining > 0:
        await asyncio.sleep(remaining)


async def _gather_superseded(store, lead: ConversationRecord, member_ids: set[str]) -> list[ConversationRecord]:
    """The thread's records overtaken on the way to this batch, in acceptance order.

    A ``superseded`` or ``merged`` record names its successor; when that successor is a member of this
    batch, or is itself carried by it, the record rides the payload's ``superseded`` so its text is not
    lost. One whose message stands handed to its target is not carried, nor what was overtaken on the way
    to it, the target holding them already. A completed turn's record names no successor, so what it
    carried is carried by no later turn. Looked for among the thread's recent records.
    """
    overtaken: dict[str, list[ConversationRecord]] = {}
    for record in await _recent_records(store, lead):
        if record.successor_id is not None and record.message_id not in member_ids:
            overtaken.setdefault(record.successor_id, []).append(record)
    carried: list[ConversationRecord] = []
    successors = list(member_ids)
    while successors:
        for record in overtaken.get(successors.pop(), []):
            if not await store.turn_handed(record.message_id):
                carried.append(record)
                successors.append(record.message_id)
    carried.sort(key=lambda r: (r.created_at, r.message_id))
    return carried


async def _recent_records(store, lead: ConversationRecord) -> list[ConversationRecord]:
    """The records of ``lead``'s thread, send records left out, newest first, bounded by the FIFO depth.

    The bound counts only records that are not send records (an unreadable member counts): the
    index is read in batches of that depth until that many were read or the index ends, so the
    sends the thread holds never use up the bound.
    """
    depth = store.settings.thread_queue_depth
    read: list[ConversationRecord] = []
    counted = 0
    after = None
    while counted < depth:
        page, unreadable = await store.list_thread_records(
            lead.route_name, lead.thread_id, limit=depth, after=after, newest_first=True
        )
        counted += unreadable
        for record in page.records:
            if counted == depth:
                break
            if record.origin != "send":
                read.append(record)
                counted += 1
        if page.next is None:
            break
        after = page.next
    return read


async def _persist_overlap(store, record: ConversationRecord) -> int:
    """Persist a merged/superseded ``record`` through the door-appropriate transition.

    Channel door: the terminal ``merge_record``/``supersede_record`` (nothing is ever sent).
    API door: ``complete_turn`` to ``pending_delivery`` carrying the ``merged``/``superseded``
    ``answer_status`` and successor, delivered as a marker exactly as a ``silent`` outcome is.
    Returns 1 transitioned, 0 no longer at intake, -1 gone.
    """
    if conversation_door_kind(record.door) == "channel":
        if record.delivery_status is DeliveryStatus.MERGED:
            return await store.merge_record(record)
        return await store.supersede_record(record)
    return await store.complete_turn(record)


async def supersede_lead(lead: ConversationRecord, successor_id: str) -> ConversationRecord:
    """Resolve ``lead`` as ``superseded`` by ``successor_id`` — no reply, no error, no delivery.

    The outcome a cancelled turn ends in: the record moves straight to its door's superseded
    terminal (channel) or to ``pending_delivery`` carrying the ``superseded`` marker (API). The
    successor is the message that took this turn's place. Raises if the record already left
    intake — an outcome was written elsewhere and this supersede would overwrite it.
    """
    store = cache.get_conversations_manager().records
    superseded = record_module._superseded_record(lead, successor_id)
    outcome = await _persist_overlap(store, superseded)
    if outcome != 1:
        raise RuntimeError(
            f"conversations: record {lead.message_id} is no longer at intake "
            f"(supersede answered {outcome}); its outcome was resolved elsewhere and the supersede is discarded"
        )
    return superseded


def turn_text(route: ConversationRoute, batch: Batch, lead_text: str) -> str:
    r"""The whole text this turn runs on.

    Under ``deliver="one"``, and for a lead that is no message turn (a pairing message, whose stored
    text is masked), it is the lead's own rendered text, one turn per message with the payload
    unchanged. Under
    ``deliver="all"`` it is the superseded texts then the batch texts, in acceptance order,
    joined with a blank line — so an agent target and a no-``start_expr`` tool both see the
    whole turn with no new seam.
    """
    if route.overlap.deliver != "all" or not is_message_turn(batch.lead):
        return lead_text
    texts = [r.inbound_text for r in batch.superseded] + [r.inbound_text for r in batch.members]
    return "\n\n".join(text for text in texts if text.strip())


def turn_attachments(
    route: ConversationRoute, batch: Batch, lead_attachments: list[MediaItem] | None
) -> list[MediaItem] | None:
    """The files this turn runs on, as :func:`turn_text` gathers its text.

    Under ``deliver="one"`` they are the lead's own. Under ``deliver="all"`` they are the superseded records' files then
    the batch's, in acceptance order; ``None`` where none carried a file.
    """
    if route.overlap.deliver != "all":
        return lead_attachments
    files = [item for r in [*batch.superseded, *batch.members] for item in r.inbound_attachments or []]
    return files or None


# -- the cancel marker + watcher ---------------------------------------------


@dataclass(frozen=True)
class _CancelMarker:
    """The per-thread cancel marker's payload — the newest accepted message on the thread."""

    message_id: str
    created_at: float


async def set_cancel_marker(record: ConversationRecord) -> None:
    """Set the thread's cancel marker to ``record`` — every accept on a ``cancel`` message route.

    ``<prefix>:overlap:cancel:{thread_id}`` = ``{message_id, created_at}``, TTL the thread lease.
    Set unconditionally (the watcher decides relevance by comparing to its batch), so a running
    turn learns of every newer message. The record store refuses to construct without the
    conversations Redis, so a worker with no backend never reaches here — it fails loudly at accept.
    """
    settings = cache.get_conversations_manager().records.settings
    key = settings.keyspace.overlap_cancel_key(record.thread_id)
    value = json.dumps({"message_id": record.message_id, "created_at": record.created_at})
    async with client_ctx(RedisClient, settings.redis) as r:
        await awaited(r.set(key, value, px=settings.thread_lease_seconds * 1000))


async def _read_cancel_marker(settings: ConversationsSettings, key: str) -> _CancelMarker | None:
    async with client_ctx(RedisClient, settings.redis) as r:
        raw = await redis_key_text(r, key)
    if raw is None:
        return None
    data = json.loads(raw)
    return _CancelMarker(message_id=data["message_id"], created_at=float(data["created_at"]))


class _CancelSignal:
    """Carries the watcher's supersede verdict to the owner so a self-cancel is told from an external one.

    ``superseded_by`` is the successor message's id once the watcher has cancelled the owner; it
    stays ``None`` when the owner's cancellation came from anywhere else (a lost lease, a shutdown).
    """

    __slots__ = ("superseded_by",)

    def __init__(self) -> None:
        self.superseded_by: str | None = None


@asynccontextmanager
async def cancel_watch(batch: Batch) -> AsyncIterator[None]:
    """Cancel the turn in favour of a newer message while the body runs — the cancel watcher.

    A task polls the shared per-thread cancel marker every ``overlap_cancel_poll_seconds``. When
    the marker names a message strictly newer than the batch's newest member it sets the signal
    and cancels the owner task; the owner translates that self-cancel into
    :class:`TurnSupersededError`. A cancel from anywhere else (a lost thread lease, a shutdown)
    passes through untouched. Cross-worker by construction: the marker lives in the shared Redis
    and the watcher runs in the holder, so there is no local fast path — one mechanism. The record
    store refuses to construct without the conversations Redis, so a watched turn always has a
    backing store — a worker with no backend fails loudly at accept, never reaches here.
    """
    settings = cache.get_conversations_manager().records.settings
    owner = asyncio.current_task()
    if owner is None:
        raise RuntimeError("cancel_watch must run inside a task to be able to cancel it")
    signal = _CancelSignal()
    watcher: asyncio.Task[None] | None = None
    try:
        watcher = asyncio.create_task(_cancel_on_newer_message(settings, batch, owner, signal))
        try:
            yield
        except asyncio.CancelledError:
            if signal.superseded_by is not None:
                # This turn's own cancel from a newer message — translate it; the task is
                # un-cancelled so the raised error propagates as a normal supersede, while a
                # cancel from anywhere else passes through untouched.
                if hasattr(owner, "uncancel"):
                    owner.uncancel()
                raise TurnSupersededError(signal.superseded_by) from None
            raise
    finally:
        pending_owner_cancel = False
        if watcher is not None:
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                # Only the watcher's own cancellation is swallowed here. A supersede cancel is
                # translated at the body's own await (above) and the outcome is persisted OUTSIDE
                # this context, so a supersede can never reach teardown with the owner still
                # cancelling; a cancel that does (a real shutdown, a lost lease) leaves
                # ``cancelling() > 0`` and is re-raised after cleanup, never absorbed.
                if owner.cancelling() > 0:
                    pending_owner_cancel = True
        if pending_owner_cancel:
            raise asyncio.CancelledError


async def _cancel_on_newer_message(
    settings: ConversationsSettings, batch: Batch, owner: asyncio.Task[object], signal: _CancelSignal
) -> None:
    """Cancel ``owner`` once the thread's cancel marker names a message newer than ``batch``, the signal set first."""
    signal.superseded_by = await _until_newer(settings, batch)
    owner.cancel()


def _newer(marker: _CancelMarker | None, batch: Batch) -> str | None:
    """The marker's message where it is newer than every member of ``batch`` in thread-index order, else ``None``.

    A marker naming a member of the batch (or an older message) is never newer.
    """
    if marker is not None and (marker.created_at, marker.message_id) > batch.newest:
        return marker.message_id
    return None


async def newer_message(batch: Batch) -> str | None:
    """The message newer than ``batch`` the thread's cancel marker names now, else ``None``: one read."""
    settings = cache.get_conversations_manager().records.settings
    return _newer(
        await _read_cancel_marker(settings, settings.keyspace.overlap_cancel_key(batch.lead.thread_id)), batch
    )


async def until_newer_message(batch: Batch) -> str:
    """The first message newer than ``batch`` the thread's cancel marker names, polled for until one does."""
    return await _until_newer(cache.get_conversations_manager().records.settings, batch)


async def _until_newer(settings: ConversationsSettings, batch: Batch) -> str:
    """Poll the thread's cancel marker until it names a message newer than ``batch``; that message's id.

    Checks immediately, then every ``overlap_cancel_poll_seconds``. A transient read error is logged and retried; a
    silent death would let a superseding message go unheeded.
    """
    key = settings.keyspace.overlap_cancel_key(batch.lead.thread_id)
    while True:
        try:
            marker = await _read_cancel_marker(settings, key)
        except Exception:
            logger.error(
                "conversations: reading the overlap-cancel marker for thread %r failed; retrying in %ss",
                batch.lead.thread_id,
                settings.overlap_cancel_poll_seconds,
                exc_info=True,
            )
        else:
            newer = _newer(marker, batch)
            if newer is not None:
                return newer
        await asyncio.sleep(settings.overlap_cancel_poll_seconds)


__all__ = [
    "Batch",
    "cancel_watch",
    "is_message_turn",
    "newer_message",
    "resolve_batch",
    "set_cancel_marker",
    "supersede_lead",
    "turn_text",
    "until_newer_message",
]
