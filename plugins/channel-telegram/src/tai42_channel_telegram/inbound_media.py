"""Fetching, ingesting, and bridging an inbound Telegram media member as typed served media.

A message carrying a photo/document/audio/voice/video/video_note/animation/sticker is mapped
onto the generic inbound-media vocabulary, its bytes fetched through ``getFile`` + the file host
and ingested through the platform's ONE ``ingest_media`` chokepoint, and the resulting turn routed
by the same reply-correlation the text path uses. A transient fetch/ingest failure raises so
Telegram redelivers; a permanent one notifies the participant and acks, preserving any caption.
"""

from __future__ import annotations

import logging
from typing import NamedTuple

from starlette.responses import Response
from tai42_contract.app import tai42_app
from tai42_contract.conversations import InboundMediaKind, InboundRejectionReason
from tai42_contract.interactions import (
    MediaOrigin,
)
from tai42_kit.conversations.inbound_media import build_inbound_media_params, inbound_media_placeholder
from tai42_kit.net import open_media_stream
from tai42_kit.net.media_faults import MEDIA_FETCH_AND_INGEST_FAULTS, media_fault_is_transient, media_rejection_reason

from tai42_channel_telegram.channel_door import CHANNEL_DOOR_NAME
from tai42_channel_telegram.client import TelegramRefusedError, get_file
from tai42_channel_telegram.connections import Bot
from tai42_channel_telegram.correlation import claim_delivery, settle_delivery
from tai42_channel_telegram.inbound_bridge import (
    _bridge,
    _ignored,
    _inbound_locale,
    _message_medium_id,
    _no_message_id,
    _provider_message_id,
    _resolve_or_bridge,
)
from tai42_channel_telegram.settings import telegram_settings

logger = logging.getLogger(__name__)

#: The most a bot may download through ``getFile``.
_BOT_DOWNLOAD_MAX_BYTES = 20 * 1024 * 1024


class _MediaMember(NamedTuple):
    """One resolved Telegram media member, mapped onto the generic inbound-media vocabulary.

    ``file_id`` is fetched through ``getFile`` + the file host; ``declared_mime`` /
    ``filename`` / ``declared_size`` are the vendor-declared metadata (absent on the members
    that carry none), handed to the ingestion seam as hints only.
    """

    file_id: str
    kind: InboundMediaKind
    declared_mime: str | None
    filename: str | None
    declared_size: int | None
    voice: bool
    animated: bool


class _MediaMessage(NamedTuple):
    """A message carrying one media member to fetch, ingest, and bridge as a typed attachment."""

    chat_id: int
    member: _MediaMember
    caption: str | None
    # The ``message_id`` the message quotes, ``None`` when it quotes none.
    reply_to_medium_message_id: str | None


class _MediaSpec(NamedTuple):
    """How one Telegram media member maps onto the generic inbound-media vocabulary."""

    member: str
    kind: InboundMediaKind
    has_mime: bool
    has_filename: bool
    voice: bool
    animated_field: str | None


# Dict-valued media members, in resolution order: ``animation`` before ``document`` because
# Telegram sends an animation as BOTH members and the animation mapping is the correct one.
_MEDIA_SPECS = (
    _MediaSpec("animation", InboundMediaKind.VIDEO, has_mime=True, has_filename=True, voice=False, animated_field=None),
    _MediaSpec(
        "video_note", InboundMediaKind.VIDEO, has_mime=False, has_filename=False, voice=False, animated_field=None
    ),
    _MediaSpec("video", InboundMediaKind.VIDEO, has_mime=True, has_filename=True, voice=False, animated_field=None),
    _MediaSpec("audio", InboundMediaKind.AUDIO, has_mime=True, has_filename=True, voice=False, animated_field=None),
    _MediaSpec("voice", InboundMediaKind.AUDIO, has_mime=True, has_filename=False, voice=True, animated_field=None),
    _MediaSpec(
        "sticker",
        InboundMediaKind.STICKER,
        has_mime=False,
        has_filename=False,
        voice=False,
        animated_field="is_animated",
    ),
    _MediaSpec(
        "document", InboundMediaKind.DOCUMENT, has_mime=True, has_filename=True, voice=False, animated_field=None
    ),
)


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) else None


def _resolve_media(message: dict[str, object]) -> _MediaMember | None:
    """The resolved :class:`_MediaMember` for a media message, or ``None`` when it carries none.

    A photo resolves to its largest size (Telegram sends sizes in ascending order, so the last
    entry). A member with no ``file_id`` cannot be fetched and is skipped as if absent.
    """
    photo = message.get("photo")
    if isinstance(photo, list) and photo:
        largest = photo[-1]
        if isinstance(largest, dict):
            file_id = _str_or_none(largest.get("file_id"))
            if file_id is not None:
                return _MediaMember(
                    file_id=file_id,
                    kind=InboundMediaKind.IMAGE,
                    declared_mime=None,
                    filename=None,
                    declared_size=_int_or_none(largest.get("file_size")),
                    voice=False,
                    animated=False,
                )
    for spec in _MEDIA_SPECS:
        member = message.get(spec.member)
        if not isinstance(member, dict):
            continue
        file_id = _str_or_none(member.get("file_id"))
        if file_id is None:
            continue
        return _MediaMember(
            file_id=file_id,
            kind=spec.kind,
            declared_mime=_str_or_none(member.get("mime_type")) if spec.has_mime else None,
            filename=_str_or_none(member.get("file_name")) if spec.has_filename else None,
            declared_size=_int_or_none(member.get("file_size")),
            voice=spec.voice,
            animated=bool(member.get(spec.animated_field)) if spec.animated_field else False,
        )
    return None


async def _bridge_media(
    bot: Bot, media: _MediaMessage, message: dict[str, object], update: dict[str, object]
) -> Response:
    """Fetch one Telegram media member, ingest it into served media, then resolve or bridge the turn.

    A file declared over the bot download bound is refused ``TOO_LARGE`` unfetched. For any other,
    ``getFile`` resolves the ``file_id`` to a file path; the bytes stream from
    ``{api_base_url}/file/bot{token}/{file_path}`` (the token rides the URL PATH — the kit's
    URL-free faults keep it out of every error/log) through the ONE ``ingest_media`` chokepoint,
    which caps, sniffs, stores, and mints a served reference. The ingest happens FIRST; the turn is
    then routed by the same reply-correlation the text path uses (:func:`_resolve_or_bridge`): a
    reply to a still-pending ask resolves that ask with the caption/placeholder text and the parity ``media_*``
    params (the answer ladder carries no typed attachment, so the attachment rides only the bridge
    fallthrough), otherwise the typed :class:`MediaItem` turn bridges.

    A TRANSIENT failure (a ``getFile`` transport fault / 5xx / 408 / 429, a stream-open
    connect/timeout/5xx/408/429, or a torn body read) RAISES so Telegram redelivers (``update_id``
    dedupes it). A PERMANENT failure (``getFile`` for an unknown/expired file, an over-cap or
    disallowed body, a store-unavailable outcome, any other 4xx or a redirect at open, an SSRF
    rejection) notifies the participant
    and acks; a caption present then ALSO bridges a text-only turn so the message is never lost. A
    rejected media that was a reply to a pending ask never resolves it — the ask stays pending and
    the participant is told the media could not be received.
    """
    medium_message_id = _message_medium_id(message)
    if medium_message_id is None:
        return _no_message_id()

    member = media.member
    if member.declared_size is not None and member.declared_size > _BOT_DOWNLOAD_MAX_BYTES:
        return await _reject_media(
            bot, media, update, InboundRejectionReason.TOO_LARGE, medium_message_id=medium_message_id
        )
    try:
        file_path = await get_file(bot.token, member.file_id)
    except TelegramRefusedError as exc:
        logger.warning("telegram inbound: getFile permanently failed for chat_id=%s: %s", media.chat_id, exc)
        return await _reject_media(
            bot, media, update, InboundRejectionReason.COULD_NOT_RECEIVE, medium_message_id=medium_message_id
        )

    file_url = f"{telegram_settings().api_base_url}/file/bot{bot.token}/{file_path}"
    origin = MediaOrigin(
        channel_id="telegram",
        participant_identity=str(media.chat_id),
        message_id=_provider_message_id(bot, update),
    )
    try:
        async with open_media_stream(file_url) as stream:
            ingested = await tai42_app.media.ingest_media(
                source=stream.chunks,
                kind_hint=member.kind,
                declared_mime=member.declared_mime or stream.content_type,
                filename=member.filename,
                declared_size=member.declared_size or stream.content_length,
                origin=origin,
                own=bot.settings.media,
            )
    except MEDIA_FETCH_AND_INGEST_FAULTS as exc:
        if media_fault_is_transient(exc):
            raise
        return await _reject_media(bot, media, update, media_rejection_reason(exc), medium_message_id=medium_message_id)

    text = media.caption or inbound_media_placeholder(member.kind, filename=ingested.item.filename, voice=member.voice)
    params = build_inbound_media_params(
        door=CHANNEL_DOOR_NAME,
        kind=member.kind,
        media_id=ingested.media_id,
        mime_type=ingested.mime,
        sha256=ingested.sha256,
        filename=ingested.item.filename,
        voice=member.voice,
        animated=member.animated,
        size=ingested.size,
    )
    return await _resolve_or_bridge(
        bot,
        media.chat_id,
        text,
        message,
        update,
        params=params,
        attachments=[ingested.item],
        reply_to_medium_message_id=media.reply_to_medium_message_id,
    )


async def _reject_media(
    bot: Bot,
    media: _MediaMessage,
    update: dict[str, object],
    reason: InboundRejectionReason,
    *,
    medium_message_id: str,
) -> Response:
    """Notify the participant a media could not be bridged, preserve any caption, and ack.

    Routes through the shared ``notify_inbound_rejected`` chokepoint (the single participant
    notice + operator event). The notice is claimed under its own delivery key
    (the bot's ``{update_id}:rejected``) and marked handled once the chokepoint returns: a redelivery
    driven by a transient fault in the caption's bridge never repeats the notice. The chokepoint
    logs a failed send of the notice and does not raise, so it is not sent again; a fault the
    chokepoint propagates (a route-resolution store fault) releases the notice's claim, so the
    redelivery notifies. When the message carried a caption, ALSO bridges a text-only turn carrying it — the
    served media does not exist, so no ``media_id``/sha/size/filename and never the raw vendor
    filename, only the kind and the vendor-declared mime. No caption -> notice + ack.
    """
    member = media.member
    claim = await claim_delivery(bot.id, f"{update['update_id']}:rejected")
    if claim is not None:
        async with settle_delivery(claim):
            await tai42_app.conversations.notify_inbound_rejected(
                channel_id="telegram",
                recipient=str(media.chat_id),
                sender_identity=bot.id,
                kind=member.kind.value,
                reason=reason,
                locale=_inbound_locale(update),
            )
    if media.caption is not None:
        # A rejected media that was a reply to a pending ask never resolves it (the media does not
        # exist): the caption bridges as a fresh turn and the ask stays pending.
        text_params = build_inbound_media_params(
            door=CHANNEL_DOOR_NAME, kind=member.kind, mime_type=member.declared_mime
        )
        return await _bridge(
            bot,
            media.chat_id,
            media.caption,
            update,
            medium_message_id=medium_message_id,
            reply_to_medium_message_id=media.reply_to_medium_message_id,
            params=text_params,
        )
    return _ignored("media rejected")
