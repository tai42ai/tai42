"""Schedule a turn as a background task under the caps, and the intake lease heartbeat.

The scheduled task holds the intake lease until the record leaves intake (so a queued turn reads as live), runs the
turn under the per-thread FIFO, and on completion either spawns delivery or resolves a record its turn task left
stranded. A message a session took keeps the thread's FIFO and lease to the end of the session's turn on it.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import time
from typing import Any

from tai42_contract.conversations import ConversationRoute, TurnSupersededError
from tai42_contract.interactions import LocationElement, MediaItem

from tai42_skeleton.app.root_task import spawn_held_root_task, spawn_root_task
from tai42_skeleton.conversations import cache, manual_inbound, working_signal
from tai42_skeleton.conversations.caps import TurnCaps
from tai42_skeleton.conversations.delivery import spawn_delivery
from tai42_skeleton.conversations.models import OVERLAP_DELIVERY_STATUSES, ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.session_taken import delivered_input
from tai42_skeleton.conversations.turn import overlap, redrive, session_turn, target
from tai42_skeleton.conversations.turn.routing import _Multichannel

logger = logging.getLogger("tai42_skeleton.conversations.turn")

# Strong references to in-flight turn tasks so one is not GC'd before it persists.
_TURN_TASKS: set[asyncio.Task] = set()


async def _schedule_turn(
    caps: TurnCaps,
    *,
    route: ConversationRoute,
    intake: ConversationRecord,
    text: str,
    intake_token: str,
    deliver_on_completion: bool,
    multichannel: _Multichannel | None = None,
    params: dict[str, str] | None = None,
    form: dict[str, Any] | None = None,
    form_tag: str | None = None,
    attachments: list[MediaItem] | None = None,
    location: LocationElement | None = None,
) -> asyncio.Future[ConversationRecord]:
    """Schedule ``intake``'s turn as a background task consuming the caller's reservation.

    Returns the future of the completed :class:`ConversationRecord`, resolved once the record left intake.

    The seam EVERY door schedules a turn through, so the overlap-cancel marker is set here, at
    accept time (never inside the queued task, which a running turn's watcher would never see):
    on a ``running="cancel"`` route, every accept of a message the overlap policy governs refreshes
    the thread's marker so a turn already in flight learns a newer message is waiting. Set
    unconditionally — the watcher decides relevance. A message or an event accepted in manual mode is
    announced here on ``conversations_inbound_manual``, beside the turn, which waits for nothing of it.

    The intake lease is refreshed OUTSIDE the caps, so a turn queued behind the FIFO reads
    as live too; it ends when the record leaves intake. A message a session took as its input leaves intake at
    the delivery: the task gives back its slot of the caps there and holds the thread's order and lease on to the
    end of the session's turn on that input, so the thread's next message is delivered after it. ``caps`` MUST be the
    instance the caller reserved on, or the reservation is released on a different instance and the slot leaks.
    """
    if route.overlap.running == "cancel" and overlap.is_message_turn(intake):
        await overlap.set_cancel_marker(intake)
    if intake.inbound_mode == "manual" and not intake.pairing:
        manual_inbound.announce_manual_inbound(route, intake)
    completed: asyncio.Future[ConversationRecord] = asyncio.get_running_loop().create_future()

    async def _run() -> None:
        lease = _IntakeLease(intake.message_id, intake_token)
        try:
            async with caps.run_reserved(intake.thread_id) as slot:
                record, batch = await _run_turn(
                    route=route,
                    intake=intake,
                    text=text,
                    multichannel=multichannel,
                    params=params,
                    form=form,
                    form_tag=form_tag,
                    attachments=attachments,
                    location=location,
                )
                await lease.end()
                completed.set_result(record)
                taken = delivered_input(record)
                if taken is not None and batch is not None:
                    slot.give_back()
                    await session_turn.until_session_turn_ended(route, batch, taken)
        finally:
            await lease.end()

    task = spawn_root_task(_run())
    _TURN_TASKS.add(task)
    task.add_done_callback(lambda t: _turn_task_done(t, completed, intake.message_id))
    if deliver_on_completion:
        completed.add_done_callback(lambda done: _spawn_delivery_on_success(done, intake.message_id))
    return completed


async def _run_turn(
    *,
    route: ConversationRoute,
    intake: ConversationRecord,
    text: str,
    multichannel: _Multichannel | None,
    params: dict[str, str] | None,
    form: dict[str, Any] | None,
    form_tag: str | None,
    attachments: list[MediaItem] | None,
    location: LocationElement | None,
) -> tuple[ConversationRecord, overlap.Batch | None]:
    """Run ``intake``'s turn under the thread's order and move its record off intake; the record and its batch.

    A ``running="cancel"`` message turn of a tool target runs under the cancel watch; a session's message, never
    cancelled once its delivery began, is superseded where a newer message is waiting before it is delivered.
    """
    batch = await overlap.resolve_batch(route, intake)
    if batch is None:
        # An earlier decision merged or superseded this record; no turn runs and its
        # already-written outcome (a channel terminal, or an API marker to deliver) stands.
        return await _settled_record(intake), None
    resolve = functools.partial(
        target._resolve_turn_record,
        route=route,
        intake=intake,
        text=overlap.turn_text(route, batch, text),
        batch=batch,
        multichannel=multichannel,
        params=params,
        form=form,
        form_tag=form_tag,
        attachments=overlap.turn_attachments(route, batch, attachments),
        location=location,
    )
    try:
        if route.overlap.running != "cancel" or not overlap.is_message_turn(intake):
            resolved, owed_greeting_thread_id = await resolve()
        elif route.target_kind != "tool":
            newer = await overlap.newer_message(batch)
            if newer is not None:
                return await overlap.supersede_lead(batch.lead, newer), batch
            resolved, owed_greeting_thread_id = await resolve()
        else:
            async with overlap.cancel_watch(route, batch):
                resolved, owed_greeting_thread_id = await resolve()
    except TurnSupersededError as exc:
        # The turn yielded (a cooperative tool, or the cancel watcher): resolve the lead
        # ``superseded`` in favour of the newer message and deliver nothing.
        return await overlap.supersede_lead(batch.lead, exc.successor_id), batch
    # Persist OUTSIDE the cancel watch (the context has exited): the outcome write is never inside the
    # cancellable region, so a supersede — translated at the body's own await above — can never orphan an
    # answered record between the write and the watcher's teardown. The owed greeting is burned INSIDE the
    # persist, only after its guarded write lands, so a cancel that supersedes this turn at the read above
    # leaves the greeting owed for the successor.
    record = await target._persist_completed(
        resolved, intake.message_id, route=route, owed_greeting_thread_id=owed_greeting_thread_id
    )
    return record, batch


async def _settled_record(intake: ConversationRecord) -> ConversationRecord:
    """The current record for a lead whose turn did not run — re-read after an earlier decision.

    A merged/superseded follower has left ``accepted``; its record (a channel terminal, or an
    API-door ``pending_delivery`` marker) is returned so the completion callback delivers or
    skips it by its own delivery status. A record gone entirely is logged loudly.
    """
    settled = await cache.get_conversations_manager().records.get_record(intake.message_id)
    if settled is None:
        logger.warning(
            "conversations: overlap lead %s left intake and its record is gone; no turn ran and nothing is delivered",
            intake.message_id,
        )
        return intake
    return settled


class _IntakeLease:
    """``message_id``'s intake lease, refreshed from its start until it ends, once: as the record leaves intake.

    So the intake re-drive reads the turn as LIVE and leaves the record to this worker — whether it
    is running or still queued behind the caps.
    """

    def __init__(self, message_id: str, token: str) -> None:
        self._refresher: asyncio.Task[None] | None = asyncio.create_task(_refresh_intake_lease(message_id, token))

    async def end(self) -> None:
        """Stop refreshing the lease; a lease already ended is left as it is."""
        refresher, self._refresher = self._refresher, None
        if refresher is None:
            return
        refresher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await refresher


async def _refresh_intake_lease(message_id: str, token: str) -> None:
    """Re-take the intake lease every ``intake_claim_refresh_seconds`` until it is released or lost.

    Runs until the record leaves intake or the lease is lost. A refresh that fails is logged and
    retried — a heartbeat that died quietly would let a live turn be reaped as stranded.
    """
    store = cache.get_conversations_manager().records
    settings = store.settings
    while True:
        await asyncio.sleep(settings.intake_claim_refresh_seconds)
        try:
            held = await store.claim_intake(message_id, time.time(), token, settings.intake_claim_lease_seconds)
        except Exception:
            logger.error(
                "conversations: refreshing the intake lease on record %s failed; retrying in %ss",
                message_id,
                settings.intake_claim_refresh_seconds,
                exc_info=True,
            )
            continue
        if held != 1:
            logger.warning(
                "conversations: record %s no longer holds this worker's intake lease (claim returned %d); its "
                "outcome is another worker's to write",
                message_id,
                held,
            )
            return


def _turn_task_done(task: asyncio.Task[None], completed: asyncio.Future[ConversationRecord], message_id: str) -> None:
    """Settle ``completed`` from the turn task that ended before it resolved it; log a failure after it did.

    A failure after the record left intake ends the hold of the thread's order before the session's turn ended; the
    record's outcome stands and the session's turn runs on and answers its sender.
    """
    _TURN_TASKS.discard(task)
    if task.cancelled():
        completed.cancel()
        return
    failure = task.exception()
    if failure is None:
        return
    if not completed.done():
        completed.set_exception(failure)
    else:
        logger.error(
            "conversations: holding the thread of record %s to its session's turn end failed; the thread's next "
            "message is delivered without waiting for it",
            message_id,
            exc_info=failure,
        )


def _spawn_delivery_on_success(task: asyncio.Future[ConversationRecord], message_id: str) -> None:
    # The turn is over on every branch below, so its indicator stops here, but where a session took the
    # message: the indicator is then the session's turn's.
    if task.cancelled():
        working_signal.stop(message_id)
        return
    exc = task.exception()
    if exc is not None or delivered_input(task.result()) is None:
        working_signal.stop(message_id)
    if exc is not None:
        logger.error(
            "conversations: turn task for record %s failed before it wrote an outcome; the record is given an "
            "error outcome and the turn is not re-run",
            message_id,
            exc_info=exc,
        )
        _spawn_intake_resolution(message_id)
        return
    status = task.result().delivery_status
    if status is DeliveryStatus.SILENT or status in OVERLAP_DELIVERY_STATUSES:
        # A channel-door silent/merged/superseded turn is terminal already; nothing is ever
        # delivered. The api-door equivalents sit at pending_delivery and are delivered like an
        # answer (a silent or overlap marker), so they fall through to the spawn below.
        return
    spawn_delivery(message_id)


def _spawn_intake_resolution(message_id: str) -> None:
    """Resolve a record this worker left at intake, in this worker, now.

    This worker owns it, and waiting out its intake lease would hold the message unanswered for that
    long.
    """
    spawn_held_root_task(
        redrive._resolve_stranded_intake(message_id),
        held=_TURN_TASKS,
        logger=logger,
        failure="conversations: resolving a record left at intake by a failed turn task failed",
    )
