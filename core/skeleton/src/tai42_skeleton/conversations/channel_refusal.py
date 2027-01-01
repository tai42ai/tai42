"""Refusing a reply on the channel door: the admission checks before any chunk is sent, and the notice.

A reply the channel can never take — a part it cannot render or draw, or an answer over the fan-out
cap — is refused before its first chunk: the record fails loudly and terminally. A refusal of a
reachable participant's reply, here or mid-send, tells them the uniform could-not-deliver notice.
"""

from __future__ import annotations

import logging
import time

from tai42_contract.channels import Channel, ChannelNotification
from tai42_contract.conversations import AnswerPart, door_channel
from tai42_kit.conversations.message_split import split_message

from tai42_skeleton.channels.capabilities import RICH_CAPABILITIES, check_channel_part, unsupported_capability
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.record_scripts import FAILED_BY_RECEIPT
from tai42_skeleton.conversations.record_store_base import Landing
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.reply_texts import resolved_reply_texts
from tai42_skeleton.conversations.sends import notification_part, recorded_send
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn_sender import answers_participant_turn
from tai42_skeleton.interactions.form_schema import option_fields_of

logger = logging.getLogger(__name__)


def notice_due(failed: Landing, *, refused: bool) -> bool:
    """Whether the participant is told after the write ``failed`` answers for.

    The write is this caller's (code 1), and either the channel refused a reachable participant's
    reply (``refused``) or a message the record counts was reported failed by receipt.
    """
    return failed.code == 1 and (refused or failed.detail == FAILED_BY_RECEIPT)


async def notify_refusal(store: ConversationRecordStore, record: ConversationRecord, channel: Channel) -> None:
    """Tell the participant the uniform could-not-deliver notice after a reachable channel refused a reply.

    A terminal, non-transport refusal on a reachable channel (an oversized answer, an unrenderable
    part, or a permanent input refusal) has already failed the record, or the channel reported a
    message of the reply failed by receipt, which ends the record ``failed`` by the receipt door or by
    the settle of its send; the participant is then sent
    the SAME uniform client-safe text a failed turn the participant sent is answered with, through the
    same channel, worded by the route's ``reply_texts.error`` in the conversation's language when it
    holds one (a fault reading either falls back to the built-in text). A transport end of a reply whose counted
    message the channel already reported failed sends it too, once, from the write that ends the record.

    It goes as the identity of the reply's route as it stands, the record's own where no route is read.

    The notice is a ``notice`` send record of its own, bounded by ``delivery_send_timeout_seconds``
    and never retried; it never changes the state of the failed reply's record. The send is
    best-effort and loud: a store fault on the notice's own record write stops the notice before it
    is sent, and that or any send failure is logged at ERROR here, because the reply's record is
    already terminally ``failed`` and there is no second delivery machine for the notice.

    Only a reply to a turn the participant sent earns the notice (:func:`answers_participant_turn`): a client
    turn's, a park completion's and a session's reply to the input it took alike. Any other record, this notice's
    own among them, fails loudly with its ``failed`` state, its ERROR log and the failed-delivery listing as the
    signal, exactly as a transport exhaustion does.
    """
    if not answers_participant_turn(record):
        return

    from tai42_skeleton.conversations.turn.standing_locales import line_wording

    route, locales = await line_wording(record)
    sender_identity = record.our_identity if route is None else route.our_identity
    notification = ChannelNotification(
        message=resolved_reply_texts(route, locales).text("error"),
        recipient=record.client_address,
        sender_identity=sender_identity,
    )
    channel_name = door_channel(record.door)
    if channel_name is None:
        raise RuntimeError(f"record {record.message_id} names no channel to send its notice on")
    try:
        await recorded_send(
            channel=channel_name,
            channel_obj=channel,
            address=await channel.resolve_address(record.client_address, sender_identity),
            parts=[notification_part(notification)],
            sent_by="notice",
            send=lambda: channel.notify(notification),
            bound=store.settings.delivery_send_timeout_seconds,
            route_name=record.route_name,
        )
    except Exception:
        logger.error(
            "conversations: could not deliver the client-safe could-not-deliver notice for record %s on channel "
            "%r; the record stays failed and the notice is not retried",
            record.message_id,
            door_channel(record.door),
            exc_info=True,
        )


def unsupported_rich_capability(channel: Channel, parts: list[AnswerPart]) -> str | None:
    """The name of the FIRST richer-send capability a part needs that ``channel`` lacks, or ``None``.

    ``None`` when every part is renderable. The capability flags are the same
    :data:`RICH_CAPABILITIES` ``notify_user`` guards on — a text-only channel advertises none, so a
    plain-text answer always passes. A part that needs
    an unadvertised capability can never be rendered, so the executor refuses the record loudly
    rather than handing the channel a field it drops.
    """
    for part in parts:
        missing = unsupported_capability(
            channel,
            {field: getattr(part, field) for field, _flag, _label, _word in RICH_CAPABILITIES},
        )
        if missing is not None:
            return missing[0]
    return None


async def admit_channel_send(
    store: ConversationRecordStore,
    record: ConversationRecord,
    channel: Channel,
    parts: list[AnswerPart],
    pending: list[tuple[int, str, bool]],
    part_texts: list[str],
    max_chars: int,
    attempts: int,
    token: str,
    settings: ConversationsSettings,
) -> int | None:
    """The pre-first-chunk admission refusals for a fresh send.

    Returns ``None`` when the send may proceed, and the failed write's code
    (:meth:`~tai42_skeleton.conversations.records.ConversationRecordStore.mark_failed`) when the
    record was refused and the send must stop. Refuses — before any chunk goes out — a part whose
    media/template/options the channel cannot render, a template or form part the channel's own checks refuse
    (:func:`~tai42_skeleton.channels.capabilities.check_channel_part`: the template hook, the subset
    walk, the form hook), and an answer whose total chunk count is over the fan-out cap. Each
    refusal fails the record and sends the uniform notice. All are ADMISSION decisions, never
    retroactive; a resume (called only when nothing is sent) is never refused here.

    ``pending`` is the send plan the send loop then runs, so a part's check reads the exact final
    chunk its template or schema rides. ``settings`` are the record's route's.
    """
    missing = unsupported_rich_capability(channel, parts)
    if missing is not None:
        return await _refuse_unrenderable_parts(store, record, channel, missing, attempts, token, settings)
    final_chunks = {part_index: chunk for part_index, chunk, final in pending if final}
    for part_index, part in enumerate(parts):
        if part.template is None and part.schema is None:
            continue
        try:
            check_channel_part(
                channel,
                message=final_chunks[part_index],
                template=part.template,
                schema=part.schema,
                option_fields=option_fields_of(part.data),
                time_zone=part.time_zone,
            )
        except ValueError as exc:
            return await _refuse_undrawable_part(store, record, channel, part_index, exc, attempts, token, settings)
    # The cap counts the chunks of EVERY part (each part is chunked independently — its
    # boundaries are message boundaries), so the whole ordered answer is bounded by one knob.
    answer_chunks = sum(len(split_message(text, max_chars)) for text in part_texts)
    if answer_chunks > settings.max_outbound_chunks:
        return await _refuse_oversized_answer(store, record, channel, answer_chunks, attempts, token, settings)
    return None


async def _refuse_oversized_answer(
    store: ConversationRecordStore,
    record: ConversationRecord,
    channel: Channel,
    chunk_count: int,
    attempts: int,
    token: str,
    settings: ConversationsSettings,
) -> int:
    """Refuse an answer past the fan-out cap: fail the record loudly, then notify the participant.

    The whole answer is refused rather than fanned out or truncated. When THIS worker's write
    terminalises the record, the reachable participant is told the uniform could-not-deliver notice
    through the same channel; a foreign takeover owns the record, so this worker sends no notice.
    Returns the failed write's code.
    """
    logger.error(
        "conversations: record %s answer splits into %d chunk(s), over the max_outbound_chunks cap of %d on "
        "channel %r; failing the record and notifying the participant",
        record.message_id,
        chunk_count,
        settings.max_outbound_chunks,
        door_channel(record.door),
    )
    failed = await store.mark_failed(
        record.message_id,
        attempts,
        time.time(),
        token,
        sends=[],
        retention_ttl_seconds=settings.answer_retention_ttl_seconds,
    )
    if notice_due(failed, refused=True):
        await notify_refusal(store, record, channel)
    return failed.code


async def _refuse_unrenderable_parts(
    store: ConversationRecordStore,
    record: ConversationRecord,
    channel: Channel,
    missing: str,
    attempts: int,
    token: str,
    settings: ConversationsSettings,
) -> int:
    """Fail a record whose parts need a richer-send capability the channel does not advertise, then notify.

    Covers a media/template/options/schema part routed to a text-only channel: the record fails
    loudly and terminally so it is never re-driven, and no half-rendered send goes out. The channel
    is reachable but refused this reply's shape, so — when THIS worker's write terminalises the
    record — the participant is told the uniform could-not-deliver notice through the same channel;
    the missing capability itself stays an operator signal in the log. Returns the failed write's code.
    """
    logger.error(
        "conversations: record %s carries a part needing %s, which channel %r does not advertise support for; "
        "failing the record (a media/template/options/schema part cannot be routed to a text-only channel)",
        record.message_id,
        missing,
        door_channel(record.door),
    )
    failed = await store.mark_failed(
        record.message_id,
        attempts,
        time.time(),
        token,
        sends=[],
        retention_ttl_seconds=settings.answer_retention_ttl_seconds,
    )
    if notice_due(failed, refused=True):
        await notify_refusal(store, record, channel)
    return failed.code


async def _refuse_undrawable_part(
    store: ConversationRecordStore,
    record: ConversationRecord,
    channel: Channel,
    part_index: int,
    refusal: ValueError,
    attempts: int,
    token: str,
    settings: ConversationsSettings,
) -> int:
    """Fail a record with a template or form part the channel's own checks refuse, then notify.

    The channel advertises the part's capability but cannot draw this part (a form outside the
    channel subset or over the channel's own form limits, a template whose parameters the channel
    cannot map). The record fails loudly and terminally so it is never re-driven, and no part of
    the reply goes out. When THIS worker's write terminalises the record, the participant is told
    the uniform could-not-deliver notice through the same channel; the refusal itself, naming the
    property, parameter or limit, stays an operator signal in the log. Returns the failed write's code.
    """
    logger.error(
        "conversations: record %s part %d cannot be drawn on channel %r: %s; failing the record before any "
        "part of the reply is sent",
        record.message_id,
        part_index + 1,
        door_channel(record.door),
        refusal,
    )
    failed = await store.mark_failed(
        record.message_id,
        attempts,
        time.time(),
        token,
        sends=[],
        retention_ttl_seconds=settings.answer_retention_ttl_seconds,
    )
    if notice_due(failed, refused=True):
        await notify_refusal(store, record, channel)
    return failed.code


__all__ = ["admit_channel_send", "notice_due", "notify_refusal", "unsupported_rich_capability"]
