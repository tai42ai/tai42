"""Channel-door delivery: chunk a produced answer through a channel's ``notify``.

Resumes an interrupted multi-message send from the per-chunk ledger without re-sending what a
provider already accepted. A reply the channel cannot take is refused before its first chunk
(:mod:`.channel_refusal`).
"""

from __future__ import annotations

import functools
import logging
import time
from typing import Literal

from tai42_contract.channels import Channel, ChannelDeliveryError, ChannelInputError, ChannelNotification, SendOutcome
from tai42_contract.conversations import AnswerPart, door_channel
from tai42_kit.conversations.message_split import split_message

from tai42_skeleton.channels.notify import prepared_notification
from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.channel_refusal import admit_channel_send, notice_due, notify_refusal
from tai42_skeleton.conversations.ledger import ChannelSendLedger, LedgerInconsistentError, SentChunk
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.outbound_order import Awaited, ordered_send, resumed_previous
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.send_models import SentMessage
from tai42_skeleton.conversations.send_scope import send_scope
from tai42_skeleton.conversations.sends import route_sender
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.interactions.moving_dates import message_with_dates_written

logger = logging.getLogger(__name__)


def _sent_messages(sent: list[SentChunk]) -> list[SentMessage]:
    """The ledger's accepted chunks as the record keeps them: each part with its ids, in send order."""
    return [SentMessage(part=chunk.part, chars=chunk.chars, provider_message_ids=chunk.outbound_ids) for chunk in sent]


async def _reply_sender(record: ConversationRecord, channel_name: str) -> str:
    """The identity the reply of ``record`` goes as: its route's as it stands, the route's connection read.

    A refusal of the route's (:func:`route_sender`) raises its :class:`ChannelDeliveryError`. A route deleted
    since the turn names no connection, and its reply goes as the identity the record was accepted on.
    """
    route = await cache.get_conversations_manager().get_route(record.route_name)
    if route is not None:
        return await route_sender(route, channel_name)
    if record.our_identity is None:
        raise RuntimeError(f"channel record {record.message_id!r} carries no our_identity to send its reply as")
    return record.our_identity


def _validate_ledger_parts(parts: list[AnswerPart], sent_by_part: dict[int, int], seen_parts: set[int]) -> None:
    """Raise :class:`LedgerInconsistentError` when the ledger cannot describe ``parts``.

    Inconsistent means a part index past the answer, a part with more characters ledgered than it
    holds, or a gap where an earlier part is not fully sent under a later part that has already
    started (for a media-only earlier part, "fully sent" means it has a ledger entry at all, since
    its char count is zero).
    """
    for part_index, chars in sent_by_part.items():
        if not 0 <= part_index < len(parts):
            raise LedgerInconsistentError(
                f"channel send ledger names part {part_index}, but the answer has {len(parts)} part(s)"
            )
        if chars > len(parts[part_index].message):
            raise LedgerInconsistentError(
                f"channel send ledger claims {chars} character(s) already sent of part {part_index} that is "
                f"{len(parts[part_index].message)} character(s) long"
            )
    if seen_parts:
        highest = max(seen_parts)
        for earlier in range(highest):
            expected = len(parts[earlier].message)
            done = earlier in seen_parts and sent_by_part.get(earlier, 0) == expected
            if not done:
                raise LedgerInconsistentError(
                    f"channel send ledger resumes at part {highest} but part {earlier} is only "
                    f"{sent_by_part.get(earlier, 0)}/{expected} character(s) sent"
                )


def _remaining_parts(parts: list[AnswerPart], sent: list[SentChunk]) -> list[tuple[int, str]]:
    """The still-unsent portion of each answer part, as ``(part_index, remaining_text)`` in order.

    The resume plan the send loop chunks and delivers. A TEXT part yields its unsent
    tail; a MEDIA-ONLY part (blank ``message``) yields one ``(part_index, "")`` entry — a single
    zero-text send carrying the part's media — but ONLY until it has a ledger entry, after which
    it is complete and contributes nothing. A single-part text answer degenerates to
    ``[(0, text[chars_sent:])]``, byte-identical to a plain per-answer resume.

    The ledger is append-only in send order, so its entries are all of part 0's chunks, then
    part 1's, and so on; :func:`_validate_ledger_parts` enforces that invariant.
    """
    sent_by_part: dict[int, int] = {}
    seen_parts: set[int] = set()
    for chunk in sent:
        sent_by_part[chunk.part] = sent_by_part.get(chunk.part, 0) + chunk.chars
        seen_parts.add(chunk.part)
    _validate_ledger_parts(parts, sent_by_part, seen_parts)
    plan: list[tuple[int, str]] = []
    for part_index, part in enumerate(parts):
        text = part.message
        remaining = text[sent_by_part.get(part_index, 0) :]
        if remaining:
            plan.append((part_index, remaining))
        elif not text.strip() and part_index not in seen_parts:
            # A media-only part carries no text but still owes one zero-text send of its media;
            # it is planned only until its ledger entry marks it delivered.
            plan.append((part_index, ""))
    return plan


def _part_notification(
    part: AnswerPart, chunk: str, record: ConversationRecord, *, sender_identity: str, final: bool
) -> ChannelNotification:
    """The :class:`ChannelNotification` for one chunk of ``part``.

    The part's rich fields (media, location, template, options, sections, header, footer, schema,
    a form part's per-send data/pages, form_tag and time_zone, and the per-send ``wording`` catalogue) ride
    the FINAL chunk of the part — its completed message — so a multi-chunk part's earlier chunks are
    plain text and the media/words/form land with the last.
    A CONTENT-ONLY part (media- or location-only) has a single final chunk of ``""``: the
    notification then carries a blank message plus that content, which the contract admits exactly
    because the content is present. ``recipient`` is the record's and ``sender_identity``
    the delivery's, never per-part. The mapping is 1:1 — every AnswerPart content/interactive
    field maps to its identically-named ChannelNotification field.
    """
    return ChannelNotification(
        message=chunk,
        recipient=record.client_address,
        sender_identity=sender_identity,
        media=part.media if final else None,
        location=part.location if final else None,
        template=part.template if final else None,
        options=part.options if final else None,
        sections=part.sections if final else None,
        header=part.header if final else None,
        footer=part.footer if final else None,
        schema=part.schema if final else None,
        data=part.data if final else None,
        pages=part.pages if final else None,
        form_tag=part.form_tag if final else None,
        wording=part.wording if final else None,
        time_zone=part.time_zone if final else None,
    )


async def _channel_delivery_preconditions(
    store: ConversationRecordStore, record: ConversationRecord, token: str, settings: ConversationsSettings
) -> tuple[Channel, str, int, str, list[AnswerPart] | None]:
    """Gate a channel record and resolve its channel, name, width, and its answer and parts as they are sent.

    Fails the record and raises loudly on an impossible state or config error (no channel name, a
    silent outcome on the channel door, no answer, an unregistered channel, or a channel with no
    resolvable split cap).
    """
    from tai42_skeleton.conversations import delivery as _pkg

    channel_name = door_channel(record.door)
    if channel_name is None:
        raise RuntimeError(f"channel record {record.message_id!r} carries no channel to deliver on")
    if record.answer_status == "silent":
        # A channel-door silent turn is terminal ``silent`` and never reaches delivery; a
        # ``silent`` answer_status on a channel record is an impossible state, raised loudly.
        raise RuntimeError(
            f"channel record {record.message_id!r} carries a silent outcome; the channel door never delivers one"
        )
    answer, answer_parts = record.delivered_answer()
    if answer is None:
        raise RuntimeError(
            f"channel record {record.message_id!r} is {record.delivery_status.value} and carries no answer to send"
        )
    try:
        channel = _pkg.tai42_app.channels.get(channel_name)
    except KeyError as exc:
        # Config error: fail the record so the sweep stops re-driving a send that could never
        # complete, then raise loudly.
        await store.mark_failed(
            record.message_id,
            await store.bump_attempt(record.message_id),
            time.time(),
            token,
            sends=[],
            retention_ttl_seconds=settings.answer_retention_ttl_seconds,
        )
        raise RuntimeError(
            f"channel {channel_name!r} is routed but is not registered on this deployment; load its channel "
            "plugin or remove the route"
        ) from exc
    # Split width: the operator override wins, else the channel's own declared ``max_message_chars``
    # cap (read off the channel, the generic per-channel seam). A channel that declares neither is a
    # loud config error — never a silent unbounded or truncated send.
    max_chars = settings.max_message_chars.get(channel_name)
    if max_chars is None:
        max_chars = getattr(channel, "max_message_chars", None)
    if max_chars is None:
        await store.mark_failed(
            record.message_id,
            await store.bump_attempt(record.message_id),
            time.time(),
            token,
            sends=[],
            retention_ttl_seconds=settings.answer_retention_ttl_seconds,
        )
        raise RuntimeError(
            f"channel {channel_name!r} declares no max_message_chars cap and none is configured; declare the "
            "channel's cap or set CONVERSATIONS_MAX_MESSAGE_CHARS"
        )
    return channel, channel_name, max_chars, answer, answer_parts


def _channel_send_plan(
    parts: list[AnswerPart], plan: list[tuple[int, str]], max_chars: int
) -> list[tuple[int, str, bool]]:
    """Flatten the resume ``plan`` to ordered ``(part_index, chunk, final)`` sends.

    Each unsent part portion is chunked at ``max_chars``, the part index rides each entry so a
    resume tells one part's chunks from the next's, and ``final`` marks the chunk carrying the part's
    media/options — the last NON-BLANK chunk of a text part, the single blank chunk of a
    MEDIA-ONLY part, and none of an all-whitespace resume TAIL of a text part (whose content and
    rich fields already went out, so marking any of it final would blank-send or double-send).
    """
    pending: list[tuple[int, str, bool]] = []
    for part_index, remaining in plan:
        remaining_chunks = split_message(remaining, max_chars)
        non_blank = [i for i, chunk in enumerate(remaining_chunks) if chunk.strip()]
        if non_blank:
            rich_at: int | None = non_blank[-1]
        elif not parts[part_index].message.strip():
            # A genuine MEDIA-ONLY part (blank ``message``): its single ``""`` chunk IS the
            # deliverable and carries the media, so it is final.
            rich_at = len(remaining_chunks) - 1
        else:
            # An all-whitespace tail of a text part whose content already went out: no chunk
            # here is final; every remaining whitespace chunk stays ledger-skip.
            rich_at = None
        for offset, chunk in enumerate(remaining_chunks):
            pending.append((part_index, chunk, offset == rich_at))
    return pending


async def _index_accepted(
    store: ConversationRecordStore,
    record: ConversationRecord,
    channel_name: str,
    sent: list[SentChunk],
    settings: ConversationsSettings,
) -> list[SentMessage]:
    """The ledger's accepted chunks as the record keeps them, their ids indexed first.

    A chunk accepted just before its worker stopped may never have reached the reverse index: a
    receipt naming an unindexed id resolves to nothing, and the report its flag holds reaches the
    record only through the index. Every re-drive passes here before it counts those chunks: the
    resumed send, and the end that finds every attempt spent. Each id is indexed under the identity its
    chunk went out as. Idempotent for a chunk already indexed. Empty on a fresh send.
    """
    ids_by_identity: dict[str, list[str]] = {}
    for chunk in sent:
        ids_by_identity.setdefault(chunk.our_identity, []).extend(chunk.outbound_ids)
    for our_identity, outbound_ids in ids_by_identity.items():
        indexed = await store.index_outbound(
            channel_name,
            our_identity,
            record.client_address,
            outbound_ids,
            record.message_id,
            retention_ttl_seconds=settings.answer_retention_ttl_seconds,
        )
        if indexed == -1:
            logger.warning(
                "conversations: record %s is gone, its thread was forgotten; the ids already sent are not indexed: %s",
                record.message_id,
                outbound_ids,
            )
    return _sent_messages(sent)


async def _fail_partial_send(
    store: ConversationRecordStore,
    ledger: ChannelSendLedger,
    record: ConversationRecord,
    channel: Channel,
    channel_name: str,
    accepted_chunks: int,
    total_chunks: int,
    attempts: int,
    token: str,
    sends: list[SentMessage],
    settings: ConversationsSettings,
    *,
    input_refusal: bool,
    notify: bool,
) -> int:
    """Mark a mid-sequence send terminal ``failed`` at once and clear the ledger under this worker's write.

    The medium offers no idempotency key, so a retry would re-send accepted chunks. The record is
    failed on the FIRST refusal (a non-retryable fault never spends the ``delivery_max_attempts``
    budget), and the ledger is cleared ONLY under this worker's own terminal write (a foreign
    takeover owns the ledger it resumes from). ``input_refusal`` selects the log wording (a
    permanent input-shape refusal vs a delivery failure); ``notify`` — set for a permanent input
    refusal and a NON-retryable delivery refusal, both the channel rejecting a reachable
    participant's reply — sends them the uniform could-not-deliver notice, but only when THIS
    worker's write terminalised the record (a foreign takeover owns it and delivers it itself).
    A retryable (transport) delivery failure fails the record without a notice: the participant
    could not be reached, so the failed-delivery listing is the signal, unless the channel already
    reported a message of the reply failed by receipt: that report owes the notice, sent here once.
    The record keeps the ``sends`` of the chunks already accepted. Returns the failed write's code.
    """
    failed = await store.mark_failed(
        record.message_id,
        attempts,
        time.time(),
        token,
        sends=sends,
        retention_ttl_seconds=settings.answer_retention_ttl_seconds,
    )
    if failed.code == 1:
        await ledger.clear(record.message_id)
    if input_refusal:
        logger.error(
            "conversations: channel %r permanently refused the input for record %s after %d/%d chunk(s) "
            "(failed write returned %d)",
            channel_name,
            record.message_id,
            accepted_chunks,
            total_chunks,
            failed.code,
            exc_info=True,
        )
    else:
        logger.error(
            "conversations: channel delivery of record %s on %r failed after %d/%d chunk(s) (failed write returned %d)",
            record.message_id,
            channel_name,
            accepted_chunks,
            total_chunks,
            failed.code,
            exc_info=True,
        )
    if notice_due(failed, refused=notify):
        await notify_refusal(store, record, channel)
    return failed.code


async def _refresh_claim_during_send(
    store: ConversationRecordStore, record: ConversationRecord, token: str, settings: ConversationsSettings
) -> None:
    """Refresh this worker's delivery claim on ``record`` from inside a chunk's send.

    A claim not held (the record gone, or the lease taken over) is one WARNING: the chunk
    completes and the next chunk's claim decides.
    """
    held = await store.claim_delivery(record.message_id, time.time(), token, settings.delivery_claim_lease_seconds)
    if held != 1:
        logger.warning(
            "conversations: the delivery claim on record %s was not refreshed during a send (claim returned %d); "
            "the chunk completes and the next claim decides",
            record.message_id,
            held,
        )


def _stop_without_claim(
    record: ConversationRecord, held: int, accepted_chunks: int, total_chunks: int, *, handed_over: bool
) -> Literal["stopped", "forgotten"]:
    """Log why the claim before a chunk answered ``held`` instead of 1, and how the send loop ends on it."""
    if held == -1:
        logger.warning(
            "conversations: record %s is gone, its thread was forgotten; its send stops after %d/%d chunk(s)",
            record.message_id,
            accepted_chunks,
            total_chunks,
        )
        return "stopped" if handed_over else "forgotten"
    logger.warning(
        "conversations: lost the delivery lease on record %s after %d/%d chunk(s) (claim returned %d); "
        "leaving the remainder to the worker that holds it now",
        record.message_id,
        accepted_chunks,
        total_chunks,
        held,
    )
    return "stopped"


async def _run_channel_send_loop(
    store: ConversationRecordStore,
    ledger: ChannelSendLedger,
    record: ConversationRecord,
    channel: Channel,
    channel_name: str,
    our_identity: str,
    pending: list[tuple[int, str, bool]],
    sent: list[SentChunk],
    sends: list[SentMessage],
    parts: list[AnswerPart],
    attempts: int,
    token: str,
    settings: ConversationsSettings,
) -> Literal["sent", "stopped", "forgotten"]:
    """Execute the pending sends under a lease refreshed before each one, appending accepted parts in place.

    Every chunk goes out as ``our_identity``, which keys its place in the participant's send order, its ledger
    entry and its index. Each accepted chunk is appended to ``sends`` with its ids, as the ledger holds it. Returns
    ``"sent"`` when every chunk went out, ``"forgotten"`` when the record was found gone before any chunk
    was handed to the channel, and ``"stopped"`` when the send stopped early otherwise: the lease was lost,
    the record was forgotten after a chunk, the provider did not answer within the send timeout (the chunk
    is left unledgered so a re-drive re-sends it), or a delivery/input refusal made the record terminal
    ``failed``.
    """
    total_chunks = len(sent) + len(pending)
    accepted_chunks = len(sent)
    handed_over = bool(sent)
    keep_claim = functools.partial(_refresh_claim_during_send, store, record, token, settings)

    async def _send_part(notification: ChannelNotification) -> SendOutcome:
        async with send_scope(settings.delivery_send_timeout_seconds, keep_claim):
            return await channel.notify(notification)

    try:
        # The answer's last sent part, which the next part holds for on a channel that confirms by receipt.
        own_previous = resumed_previous(
            store,
            channel,
            provider_message_id=next((chunk.outbound_ids[-1] for chunk in reversed(sent) if chunk.outbound_ids), None),
        )
        for part_index, chunk, final in pending:
            # Refresh the lease BEFORE each send; every hold inside the send refreshes it again
            # (``_refresh_claim_during_send``), so the whole notify window is covered by a claim this worker holds.
            held = await store.claim_delivery(
                record.message_id, time.time(), token, settings.delivery_claim_lease_seconds
            )
            if held != 1:
                return _stop_without_claim(record, held, accepted_chunks, total_chunks, handed_over=handed_over)
            if not chunk.strip() and not final:
                # A whitespace-only, non-final chunk carries neither text nor rich fields: it is
                # ledgered so the resume arithmetic stays exact, and no provider call is made.
                await ledger.append(
                    record.message_id,
                    len(chunk),
                    [],
                    part=part_index,
                    our_identity=our_identity,
                    retention_ttl_seconds=settings.answer_retention_ttl_seconds,
                )
                sends.append(SentMessage(part=part_index, chars=len(chunk), provider_message_ids=[]))
                accepted_chunks += 1
                continue
            notification = await prepared_notification(
                channel,
                _part_notification(parts[part_index], chunk, record, sender_identity=our_identity, final=final),
            )
            handed_over = True
            try:
                sent_outcome = await ordered_send(
                    store,
                    channel,
                    channel_name=channel_name,
                    our_identity=our_identity,
                    client_address=record.client_address,
                    own_previous=own_previous,
                    send=functools.partial(_send_part, notification),
                )
            except TimeoutError:
                # Indeterminate: the provider may have taken the chunk. It is deliberately NOT
                # ledgered, so a re-drive re-sends it — a duplicate is the cheaper side of a loss.
                logger.exception(
                    "conversations: channel %r did not answer within %ss for chunk %d/%d of record %s; the chunk is "
                    "indeterminate and is left unledgered for a re-drive to re-send",
                    channel_name,
                    settings.delivery_send_timeout_seconds,
                    accepted_chunks + 1,
                    total_chunks,
                    record.message_id,
                )
                return "stopped"
            # Ledger BEFORE the reverse index: a crash between the two costs an unresolvable
            # receipt, a crash before the ledger costs a duplicate.
            accepted = list(sent_outcome.message_ids)
            if accepted:
                own_previous = Awaited(accepted[-1], time.time())
            await ledger.append(
                record.message_id,
                len(chunk),
                accepted,
                part=part_index,
                our_identity=our_identity,
                retention_ttl_seconds=settings.answer_retention_ttl_seconds,
            )
            indexed = await store.index_outbound(
                channel_name,
                our_identity,
                record.client_address,
                accepted,
                record.message_id,
                retention_ttl_seconds=settings.answer_retention_ttl_seconds,
            )
            if indexed == -1:
                logger.warning(
                    "conversations: record %s is gone, its thread was forgotten; the ids of this chunk are not "
                    "indexed: %s",
                    record.message_id,
                    accepted,
                )
            sends.append(SentMessage(part=part_index, chars=len(chunk), provider_message_ids=accepted))
            accepted_chunks += 1
    except ChannelDeliveryError as exc:
        # A NON-retryable delivery refusal (a vendor validation rejection, a hard 4xx, a bad
        # recipient) is the channel refusing a reachable participant's reply, so it earns the
        # notice; a retryable one is transport and does not.
        await _fail_partial_send(
            store,
            ledger,
            record,
            channel,
            channel_name,
            accepted_chunks,
            total_chunks,
            attempts,
            token,
            sends,
            settings,
            input_refusal=False,
            notify=not exc.retryable,
        )
        return "stopped"
    except ChannelInputError:
        await _fail_partial_send(
            store,
            ledger,
            record,
            channel,
            channel_name,
            accepted_chunks,
            total_chunks,
            attempts,
            token,
            sends,
            settings,
            input_refusal=True,
            notify=True,
        )
        return "stopped"
    return "sent"


async def _settle_full_send(
    store: ConversationRecordStore,
    ledger: ChannelSendLedger,
    record: ConversationRecord,
    channel: Channel,
    sends: list[SentMessage],
    attempts: int,
    token: str,
    settings: ConversationsSettings,
) -> None:
    """Move a record whose every chunk went out to provisional, with its fallback confirmation.

    Where the receipts taken during the send already decide the record, it goes straight to that
    terminal; a message reported failed is told to the participant here, after the answer's last
    message. The ledger is cleared only where this worker's write settled the record.
    """
    from tai42_skeleton.conversations import delivery as _pkg

    outcome = await store.mark_provisional(
        record.message_id,
        sends,
        attempts,
        time.time(),
        token,
        retention_ttl_seconds=settings.answer_retention_ttl_seconds,
    )
    if outcome == 1:
        await ledger.clear(record.message_id)
        # Fallback confirmation for a medium whose receipt never arrives.
        _pkg._spawn(_pkg._confirm_after_grace(record.message_id, settings.delivery_grace_seconds))
        return
    if outcome == 2:
        await ledger.clear(record.message_id)
        logger.info(
            "conversations: record %s delivered: every message it sent was reported delivered during the send",
            record.message_id,
        )
        return
    if outcome == 3:
        await ledger.clear(record.message_id)
        logger.error(
            "conversations: record %s ends failed: the channel reported a message of its answer FAILED during the send",
            record.message_id,
        )
        await notify_refusal(store, record, channel)
        return
    if outcome == -1:
        logger.warning(
            "conversations: record %s is gone, its thread was forgotten; it was sent in full and its send ledger is "
            "left to expire",
            record.message_id,
        )
        return
    # The record left this worker's hands; its ledger belongs to whoever holds it now.
    logger.warning(
        "conversations: record %s was not moved to provisional after a full send (provisional write returned "
        "%d); the send ledger is left for the worker that owns it now",
        record.message_id,
        outcome,
    )


def _stop_working_signal(record: ConversationRecord) -> None:
    """Stop the indicator the participant sees for the message ``record``'s send answers, as it is about to go out.

    A session's reply answers the message its turn took. A greeting on a message whose session still owes the
    reply answers nothing yet. A loop running in another process is not in this one's registry; its per-tick
    read of the record ends it instead.
    """
    from tai42_skeleton.conversations import working_signal

    of_session = record.target_kind == "session"
    if of_session and record.reply_pending:
        return
    working_signal.stop(record.message_id)
    if of_session and record.turn_message_id is not None:
        working_signal.stop(record.turn_message_id)


async def _deliver_channel(
    store: ConversationRecordStore, record: ConversationRecord, token: str, settings: ConversationsSettings
) -> bool:
    """Drive one channel record's send to provisional under ``settings``, its route's, resuming from the ledger.

    Never re-sends an accepted chunk. Returns ``False`` only where the record was found gone before
    any chunk was handed to the channel. Orchestrates: preconditions → ledger read + resume plan →
    the route's identity and connection → fresh-send admission → send plan → send loop → mark
    provisional + fallback confirmation.
    """
    _stop_working_signal(record)

    channel, channel_name, max_chars, answer, answer_parts = await _channel_delivery_preconditions(
        store, record, token, settings
    )

    # A single plain-text answer is one text-only part; a richer or multi-message answer delivers
    # each part as its own message, in order. The send loop is IDENTICAL either way, so the
    # single-part path stays byte-exact with a plain per-answer send.
    parts = [message_with_dates_written(part) for part in answer_parts or [AnswerPart(message=answer)]]
    part_texts = [part.message for part in parts]
    ledger = cache.get_conversations_manager().send_ledger
    # Account the attempt BEFORE the first fallible step, so every fault below is bounded by
    # ``delivery_max_attempts`` instead of leaving the record pending_delivery forever.
    attempts = await store.bump_attempt(record.message_id)
    try:
        sent = await ledger.sent_chunks(record.message_id)
        plan = _remaining_parts(parts, sent)
    except LedgerInconsistentError:
        # A ledger that cannot describe the answer can never resume, so the record is failed here
        # before the refusal is raised. A transient store fault instead propagates, leaving the
        # record for the sweep to re-drive.
        failed = await store.mark_failed(
            record.message_id,
            attempts,
            time.time(),
            token,
            sends=[],
            retention_ttl_seconds=settings.answer_retention_ttl_seconds,
        )
        if failed.code == 1:
            await ledger.clear(record.message_id)
        raise

    if attempts == -1 and not sent:
        return False

    # One send plan, built before admission: admission checks the very chunks the loop sends.
    pending = _channel_send_plan(parts, plan, max_chars)
    sends = await _index_accepted(store, record, channel_name, sent, settings)
    try:
        our_identity = await _reply_sender(record, channel_name)
    except ChannelDeliveryError:
        # The route has no account to answer the participant from, so they are told nothing.
        failed_code = await _fail_partial_send(
            store,
            ledger,
            record,
            channel,
            channel_name,
            len(sent),
            len(sent) + len(pending),
            attempts,
            token,
            sends,
            settings,
            input_refusal=False,
            notify=False,
        )
        return bool(sent) or failed_code != -1
    if not sent:
        refused = await admit_channel_send(
            store, record, channel, parts, pending, part_texts, max_chars, attempts, token, settings
        )
        if refused is not None:
            return refused != -1

    if sent:
        logger.info(
            "conversations: resuming channel delivery of record %s on %r at character %d/%d (%d chunk(s) already "
            "accepted by the provider)",
            record.message_id,
            channel_name,
            sum(chunk.chars for chunk in sent),
            len(answer),
            len(sent),
        )
    ended = await _run_channel_send_loop(
        store,
        ledger,
        record,
        channel,
        channel_name,
        our_identity,
        pending,
        sent,
        sends,
        parts,
        attempts,
        token,
        settings,
    )
    if ended != "sent":
        return ended != "forgotten"

    await _settle_full_send(store, ledger, record, channel, sends, attempts, token, settings)
    return True
