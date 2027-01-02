"""Rich content that never answers a pending ask: inbound media, location, contacts, and reactions.

Media, a location and contacts each bridge as a fresh conversation turn; a reaction goes to the
platform's reaction door.

INBOUND MEDIA: WhatsApp media arrives as a Graph media ``id``. The channel looks up the object's
short-lived, Bearer-authenticated lookaside url (:func:`~tai42_channel_whatsapp.media_download.fetch_media_metadata`),
downloads the bytes in a single Bearer-authenticated request
(:func:`~tai42_channel_whatsapp.media_download.open_media_download`; redirects are not followed — a redirect
answer is a permanent fetch fault), and ingests them through the platform's ``app.media.ingest_media``
chokepoint, which caps, sniffs,
stores, and mints a served ``{MEDIA_ROUTE_PREFIX}{id}`` reference. The bridged turn then carries
BOTH the typed :class:`MediaItem` ``attachments`` entry and the parity ``media_*`` params off that
one ingest. A transient fetch fault (a 5xx, a timeout, a torn read) raises so the webhook returns
non-2xx and Meta redelivers (idempotent through the message's ``wamid`` claim); a permanent fault
(the media is gone, over the cap, a disallowed type, or no store) rejects with a participant notice
and, when a caption rode with it, bridges the caption as a text-only turn so no message is lost.
Inbound LOCATION has a fully in-contract typed shape (:class:`LocationElement`) and lands on
``accept(location=...)``.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from pydantic import ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.channels import MessageReactionIn
from tai42_contract.conversations import InboundMediaKind, InboundRejectionReason, ReactionRateLimitedError
from tai42_contract.interactions import (
    IngestedMedia,
    MediaOrigin,
)
from tai42_contract.interactions.models import LocationElement
from tai42_kit.conversations.entry_params import put_entry_param
from tai42_kit.conversations.inbound_media import build_inbound_media_params, inbound_media_placeholder
from tai42_kit.model_refusals import refused_fields_text
from tai42_kit.net import MediaFetchError
from tai42_kit.net.media_faults import MEDIA_FETCH_AND_INGEST_FAULTS, media_fault_is_transient, media_rejection_reason

from tai42_channel_whatsapp.channel_door import CHANNEL_DOOR_NAME
from tai42_channel_whatsapp.connection import SendingNumber
from tai42_channel_whatsapp.correlation import claim_delivery, settle_delivery
from tai42_channel_whatsapp.inbound.answers import bridge_inbound
from tai42_channel_whatsapp.inbound.params import MessageContext, merged_params
from tai42_channel_whatsapp.media_download import fetch_media_metadata, media_endpoint_host, open_media_download

logger = logging.getLogger(__name__)


async def handle_media(
    message: dict[str, Any],
    number: SendingNumber,
    wa_id: str,
    wamid: str,
    context: MessageContext,
    *,
    message_type: str,
) -> None:
    """Fetch an inbound media message's bytes, ingest them, and bridge it as a fresh turn.

    Looks up the Graph media object's lookaside url, streams the bytes through
    ``app.media.ingest_media`` (which caps/sniffs/stores and mints a served reference), and
    bridges a turn carrying the typed :class:`MediaItem` ``attachments`` entry AND the parity
    ``media_*`` params off that one ingest. The caption is the turn text (a faithful ``[kind]``
    placeholder when caption-less); the placeholder label and ``media_filename`` both use the
    seam's SANITISED ``ingested.item.filename``, never the raw vendor name. A TRANSIENT fetch
    fault raises so Meta redelivers (the wamid's claim is released); a PERMANENT fault rejects with
    a participant notice via :func:`_reject_media`. Media never answers a pending ask (a photo
    cannot satisfy a text/select/form question): it always bridges, leaving any parked ask
    untouched.
    """
    media = message.get(message_type)
    media = media if isinstance(media, dict) else {}
    kind = InboundMediaKind(message_type)
    caption = _media_caption(media)
    voice = media.get("voice") is True
    animated = media.get("animated") is True
    declared_mime = media.get("mime_type")

    try:
        ingested = await _fetch_and_ingest(number, media, kind, wa_id, wamid)
    except MEDIA_FETCH_AND_INGEST_FAULTS as exc:
        if media_fault_is_transient(exc):
            # Transient (a 5xx/timeout/torn read): 5xx the webhook so Meta redelivers — the wamid's
            # claim is released, so the redelivery is re-processed rather than deduped away.
            raise
        reason = media_rejection_reason(exc)
        await _reject_media(
            number,
            wa_id,
            wamid,
            kind,
            caption,
            declared_mime,
            reason,
            context.params,
            reply_to_medium_message_id=context.reply_to_medium_message_id,
        )
        return

    text = caption or inbound_media_placeholder(kind, filename=ingested.item.filename, voice=voice)
    media_params = build_inbound_media_params(
        door=CHANNEL_DOOR_NAME,
        kind=kind,
        media_id=ingested.media_id,
        mime_type=ingested.mime,
        sha256=ingested.sha256,
        filename=ingested.item.filename,
        voice=voice,
        animated=animated,
        size=ingested.size,
    )
    await bridge_inbound(
        number.phone_number_id,
        wa_id,
        text,
        wamid,
        params=merged_params(context.params, media_params),
        reply_to_medium_message_id=context.reply_to_medium_message_id,
        attachments=[ingested.item],
    )


def _media_caption(media: dict[str, Any]) -> str | None:
    """The inbound media message's caption, stripped, or ``None`` when blank or absent."""
    caption = media.get("caption")
    if isinstance(caption, str) and caption.strip():
        return caption.strip()
    return None


async def _fetch_and_ingest(
    number: SendingNumber, media: dict[str, Any], kind: InboundMediaKind, wa_id: str, wamid: str
) -> IngestedMedia:
    """Look up the media object, stream its bytes, and ingest them into the served-media store.

    Raises the kit fetch faults / contract ingest faults for :func:`handle_media` to classify; a
    media object with no fetchable id is a permanent, participant-visible failure (the metadata
    lookup already makes an absent lookaside ``url`` one). The vendor-declared mime/size ride
    the ingest, and the origin binds the item to this message at ingest.
    """
    media_id = media.get("id")
    if not isinstance(media_id, str) or not media_id:
        raise MediaFetchError(host=media_endpoint_host(), status_code=404)
    meta = await fetch_media_metadata(number, media_id)
    async with open_media_download(number, meta["url"]) as stream:
        return await tai42_app.media.ingest_media(
            source=stream.chunks,
            kind_hint=kind,
            declared_mime=meta.get("mime_type") or media.get("mime_type") or stream.content_type,
            filename=media.get("filename"),
            declared_size=meta.get("file_size") or stream.content_length,
            origin=MediaOrigin(channel_id="whatsapp", participant_identity=wa_id, message_id=wamid),
            own=number.settings.media,
        )


async def _reject_media(
    number: SendingNumber,
    wa_id: str,
    wamid: str,
    kind: InboundMediaKind,
    caption: str | None,
    declared_mime: str | None,
    reason: InboundRejectionReason,
    base_params: dict[str, str],
    *,
    reply_to_medium_message_id: str | None,
) -> None:
    """Reject an inbound media the platform could not receive, notifying the participant once.

    Tells the participant once via the rejection facet. The notice is claimed under its own
    delivery key (``f"{wamid}:rejected"`` — which cannot collide with a bare wamid, as wamids carry
    no colon) and marked handled once the chokepoint returns: a redelivery driven by a retryable
    fault in the caption's bridge never repeats the notice. The chokepoint logs a failed send of
    the notice and does not raise, so it is not sent again; a fault the chokepoint propagates (a
    route-resolution store fault) releases the notice's claim, so the redelivery notifies. When a
    caption rode with the media its text is not lost — it bridges as a text-only turn carrying the
    generic kind + declared-mime params (no served id, sha, size, or filename: the media does not
    exist). With no caption the notice is the whole outcome.
    """
    claim = await claim_delivery(f"{wamid}:rejected")
    if claim is not None:
        async with settle_delivery(claim):
            await tai42_app.conversations.notify_inbound_rejected(
                channel_id="whatsapp",
                recipient=wa_id,
                sender_identity=number.phone_number_id,
                kind=kind.value,
                reason=reason,
            )
    if caption:
        media_params = build_inbound_media_params(door=CHANNEL_DOOR_NAME, kind=kind, mime_type=declared_mime)
        await bridge_inbound(
            number.phone_number_id,
            wa_id,
            caption,
            wamid,
            params=merged_params(base_params, media_params),
            reply_to_medium_message_id=reply_to_medium_message_id,
        )


async def handle_location(
    message: dict[str, Any], number: SendingNumber, wa_id: str, wamid: str, context: MessageContext
) -> None:
    """Bridge an inbound location as a fresh turn carrying a typed :class:`LocationElement`.

    ``latitude``/``longitude`` build the typed ``location`` handed to ``accept`` (a
    machine-consumable field, not a param); the turn text is the shared ``name`` or
    ``address``, else the coordinates (never blank). A location whose coordinates are missing
    or out of the contract's ranges (or whose labels carry control characters) degrades to a
    text-only bridge — the reply is never lost. Location never answers a pending ask.
    """
    location_field = message.get("location")
    location_field = location_field if isinstance(location_field, dict) else {}
    latitude = location_field.get("latitude")
    longitude = location_field.get("longitude")
    name = location_field.get("name")
    address = location_field.get("address")
    name = name.strip() if isinstance(name, str) and name.strip() else None
    address = address.strip() if isinstance(address, str) and address.strip() else None

    location: LocationElement | None = None
    if isinstance(latitude, int | float) and isinstance(longitude, int | float):
        try:
            location = LocationElement(latitude=float(latitude), longitude=float(longitude), name=name, address=address)
        except ValidationError as exc:
            logger.warning(
                "whatsapp inbound location %s rejected (%s); bridging as text only", wamid, refused_fields_text(exc)
            )

    if name:
        text = name
    elif address:
        text = address
    elif isinstance(latitude, int | float) and isinstance(longitude, int | float):
        text = f"location: {latitude}, {longitude}"
    else:
        text = "[location]"

    await bridge_inbound(
        number.phone_number_id,
        wa_id,
        text,
        wamid,
        params=context.params or None,
        reply_to_medium_message_id=context.reply_to_medium_message_id,
        location=location,
    )


async def handle_contacts(
    message: dict[str, Any], number: SendingNumber, wa_id: str, wamid: str, context: MessageContext
) -> None:
    """Bridge inbound contact card(s) as a fresh turn.

    Contacts have no shared typed shape, so they ride ``params`` (per the contract's
    contacts→params guidance): ``contacts_count`` and the raw ``contacts`` array as compact
    JSON (dropped when it exceeds the per-value transport cap — ``contacts_count`` still
    rides). The turn text is the shared contact name(s), else a placeholder.
    """
    contacts = message.get("contacts")
    contacts = contacts if isinstance(contacts, list) else []
    names: list[str] = []
    for contact in contacts:
        name = contact.get("name") if isinstance(contact, dict) else None
        formatted = name.get("formatted_name") if isinstance(name, dict) else None
        if isinstance(formatted, str) and formatted.strip():
            names.append(formatted.strip())
    text = ", ".join(names) if names else "[contact card]"

    contact_params: dict[str, str] = {}
    put_entry_param(contact_params, "contacts_count", str(len(contacts)), door=CHANNEL_DOOR_NAME)
    put_entry_param(contact_params, "contacts", json.dumps(contacts, ensure_ascii=False), door=CHANNEL_DOOR_NAME)
    await bridge_inbound(
        number.phone_number_id,
        wa_id,
        text,
        wamid,
        params=merged_params(context.params, contact_params),
        reply_to_medium_message_id=context.reply_to_medium_message_id,
    )


async def handle_reaction(
    message: dict[str, Any],
    number: SendingNumber,
    wa_id: str,
    wamid: str,
    context: MessageContext,  # noqa: ARG001 - every kind's handler is called so; a reaction quotes no message
) -> None:
    """Hand an inbound emoji reaction, or its removal, to the platform's reaction door.

    A payload with no ``emoji`` is a removal. A reaction with no route or no thread, and one over the
    rate cap, is logged and dropped; any other failure propagates, so Meta redelivers. A reaction never
    answers a pending ask.
    """
    payload = message["reaction"]
    emoji = payload.get("emoji")
    reaction = MessageReactionIn(
        event_id=wamid,
        emoji=emoji,
        removed=emoji is None,
        participant=wa_id,
        medium_message_id=payload["message_id"],
    )
    try:
        await tai42_app.conversations.accept_reaction("whatsapp", number.phone_number_id, wa_id, wa_id, reaction)
    except (LookupError, ReactionRateLimitedError) as exc:
        logger.warning("whatsapp reaction %s dropped: %s", wamid, exc)
