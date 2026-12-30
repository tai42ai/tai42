"""The files of a Slack message: each fetched, served by the platform and bridged as a turn of its own."""

from __future__ import annotations

from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.conversations import InboundMediaKind, InboundRejectionReason
from tai42_contract.interactions import IngestedMedia, MediaOrigin
from tai42_kit.conversations.inbound_media import build_inbound_media_params, inbound_media_placeholder
from tai42_kit.net import open_media_stream
from tai42_kit.net.media_faults import (
    MEDIA_FETCH_AND_INGEST_FAULTS,
    inbound_media_kind_for_mime,
    media_fault_is_transient,
    media_rejection_reason,
)

from tai42_channel_slack.channel_door import CHANNEL_DOOR_NAME
from tai42_channel_slack.client import SlackCallError, file_info
from tai42_channel_slack.connection import SlackBot
from tai42_channel_slack.inbound.routing import bridge_message, refuse_content


async def bridge_files(
    event: dict[str, Any],
    bot: SlackBot,
    channel: str,
    event_id: str,
    *,
    caption: str | None,
    medium_message_id: str,
    reply_to_medium_message_id: str | None,
) -> bool:
    """Bridge a ``file_share`` message, one served attachment per file, none dropped; whether any turn was bridged.

    Slack allows several files in one message and the ``media_*`` vocabulary holds one, so each file bridges
    its own turn under ``<event_id>-<index>``. ``caption`` rides the first file bridged, or a plain text turn
    under ``event_id`` where none was; every other turn carries the placeholder, so none is empty. A file that
    can never be received gets its notice while the others still bridge; a transient fault raises, so the door
    frees the event and Slack redelivers it.
    """
    user = event.get("user")
    if not isinstance(user, str) or not user:
        raise ValueError(f"slack file_share event {event_id} carries no user")
    files = event.get("files")
    if not isinstance(files, list) or not files:
        raise ValueError(f"slack file_share event {event_id} carries no files")
    described = [await _described(bot, file) for file in files]
    bridged = False

    for index, file in enumerate(described):
        kind = inbound_media_kind_for_mime(_declared_mime(file))
        ingested = await _receive_file(file, kind, bot, user, f"{event_id}-{index}")
        if isinstance(ingested, InboundRejectionReason):
            await refuse_content(bot, channel, f"{event_id}-{index}", kind=kind.value, reason=ingested)
            continue
        # The served id and the sanitised filename: the vendor's own never enter a turn.
        placeholder = inbound_media_placeholder(kind, filename=ingested.item.filename)
        await bridge_message(
            bot,
            channel,
            caption if caption is not None and not bridged else placeholder,
            event_id,
            medium_message_id=medium_message_id,
            reply_to_medium_message_id=reply_to_medium_message_id,
            attachments=[ingested.item],
            params=build_inbound_media_params(
                door=CHANNEL_DOOR_NAME,
                kind=kind,
                media_id=ingested.media_id,
                mime_type=ingested.mime,
                sha256=ingested.sha256,
                filename=ingested.item.filename,
                size=ingested.size,
            ),
            provider_message_id=f"{event_id}-{index}",
        )
        bridged = True

    if caption is None or bridged:
        return bridged
    # No single file is the caption's, so the first one's kind and declared type stand for the message.
    mime = _declared_mime(described[0])
    await bridge_message(
        bot,
        channel,
        caption,
        event_id,
        medium_message_id=medium_message_id,
        reply_to_medium_message_id=reply_to_medium_message_id,
        params=build_inbound_media_params(
            door=CHANNEL_DOOR_NAME, kind=inbound_media_kind_for_mime(mime), mime_type=mime
        ),
    )
    return True


async def _described(bot: SlackBot, file: dict[str, Any]) -> dict[str, Any] | None:
    """``file`` with its details, asked of Slack where it came without them; ``None`` where Slack refuses to tell."""
    if file.get("file_access") != "check_file_info":
        return file
    try:
        return await file_info(bot, file["id"])
    except SlackCallError as exc:
        if exc.error is None:
            raise
        return None


async def _receive_file(
    file: dict[str, Any] | None, kind: InboundMediaKind, bot: SlackBot, user: str, message_id: str
) -> IngestedMedia | InboundRejectionReason:
    """One file fetched and ingested into served media, or why it never can be; a transient fault raises."""
    if file is None:
        return InboundRejectionReason.COULD_NOT_RECEIVE
    filename = _nonempty_str(file.get("name"))
    # A file kept on another service has that service's address, which must never see the bot's token.
    external = file.get("is_external") is True
    url = _nonempty_str(file.get("url_private"))
    if not external:
        url = _nonempty_str(file.get("url_private_download")) or url
    if url is None:
        return InboundRejectionReason.UNSUPPORTED_TYPE if filename is None else InboundRejectionReason.COULD_NOT_RECEIVE
    mime = _declared_mime(file)
    size = file.get("size")
    headers = None if external else {"Authorization": f"Bearer {bot.token.get_secret_value()}"}
    try:
        async with open_media_stream(url, headers=headers, follow_redirects=False) as stream:
            return await tai42_app.media.ingest_media(
                source=stream.chunks,
                kind_hint=kind,
                declared_mime=mime or stream.content_type,
                filename=filename,
                declared_size=(size if isinstance(size, int) else None) or stream.content_length,
                origin=MediaOrigin(channel_id="slack", participant_identity=user, message_id=message_id),
                own=bot.settings.media,
            )
    except MEDIA_FETCH_AND_INGEST_FAULTS as exc:
        if media_fault_is_transient(exc):
            raise
        return media_rejection_reason(exc)


def _declared_mime(file: dict[str, Any] | None) -> str | None:
    return _nonempty_str(file.get("mimetype")) if file is not None else None


def _nonempty_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None
