"""The author-facing ``notify_user`` surface — one fire-and-forget message to a human, no reply expected.

Unlike ``ask`` there is no interaction, no ticket, no callback and no
blocking wait: the named channel sends the message and the call returns as soon
as the medium accepts it ("sent" means accepted by the medium, not seen by a
human). One send attempt, no retry; every failure raises loudly
(``ChannelDeliveryError`` from the channel, ``ChannelInputError`` when the channel
permanently refuses the input's shape, ``NotImplementedError`` from a
channel that cannot notify).

``channel`` is optional: with a named channel the message is delivered on that
medium; with ``channel=None`` it is recorded to the internal notifications sink
(the Studio inbox reads it back), so nothing is ever silently dropped.

``audience`` is the PRINCIPAL whose in-app inbox shows the message — distinct from
``recipient`` (a channel delivery address). The one write clamp decides it by the writer's
role: a non-administrator's send with none is addressed to their own principal, an
administrator's (or the platform's own) is deployment-wide. Every send records the in-app
entry REGARDLESS of whether a channel also delivers it, so a notification sent with
``channel="sms"`` and ``audience=A`` both pushes to SMS AND lands in A's in-app feed (matching
``ask``, which always persists).
"""

from __future__ import annotations

import logging
from typing import Any

from tai42_contract.access_control import acting_principal
from tai42_contract.channels import (
    NOTIFICATION_ADDRESS_MAX_CHARS,
    Channel,
    ChannelAddress,
    ChannelInputError,
    ChannelNotification,
    ChannelTemplate,
    Option,
    OptionSection,
    SendOutcome,
)
from tai42_contract.interactions.models import (
    MEDIA_ROUTE_PREFIX,
    FormData,
    FormPage,
    LocationElement,
    MediaItem,
    Wording,
    check_form_data,
    check_form_pages,
    check_form_wording_fields,
)
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.access_control.user import acting_key
from tai42_skeleton.access_control.write_audience import Addressee, clamp_write_audience
from tai42_skeleton.channels.capabilities import check_channel_part, unsupported_capability
from tai42_skeleton.channels.notifications_sink import record_notification
from tai42_skeleton.channels.registry import resolve_channel
from tai42_skeleton.channels.send_receipts import index_send, record_send_receipt
from tai42_skeleton.channels.send_span import active_trace_id, send_span
from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.outbound_order import confirms_delivery_by_receipt
from tai42_skeleton.conversations.run_identity import conversation_sender_identity
from tai42_skeleton.conversations.send_media import SendClaim, open_send_claim, resolved_address
from tai42_skeleton.conversations.sends import notification_media, notification_part, recorded_send
from tai42_skeleton.conversations.settings import conversations_settings
from tai42_skeleton.interactions.form_schema import option_fields_of
from tai42_skeleton.interactions.media import substitute_media
from tai42_skeleton.interactions.moving_dates import message_with_dates_written
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.settings.public_base_url import PUBLIC_BASE_URL_SETTING, public_base_url_settings

logger = logging.getLogger(__name__)


class SenderIdentityNotAllowedError(Exception):
    """A caller supplied ``sender_identity`` on the ``notify_user`` door.

    ``sender_identity`` is set by the platform from the conversation a send goes into; a
    caller-supplied value is rejected, never honored — it would let a caller pick which of an
    operator's sending identities a message leaves from. A domain exception, not the operations-layer
    ``BadRequestError``, so this module needs no upward dependency; the door maps it.
    """


def _guard_channel_capabilities(
    channel_obj: Channel,
    channel: str,
    *,
    media: list[MediaItem] | None,
    location: LocationElement | None,
    template: ChannelTemplate | None,
    options: list[Option] | None,
    sections: list[OptionSection] | None,
    schema: dict[str, Any] | None,
) -> None:
    """Central capability gate — a channel that does not advertise the matching flag is refused the field.

    The flags and the fields they gate are :data:`RICH_CAPABILITIES`. Raises
    ``NotImplementedError`` naming the capability for any advertised-capability miss. Runs BEFORE
    any feed write so a refused rich send leaves no phantom feed entry.
    """
    missing = unsupported_capability(
        channel_obj,
        {
            "media": media,
            "location": location,
            "template": template,
            "options": options,
            "sections": sections,
            "schema": schema,
        },
    )
    if missing is not None:
        raise NotImplementedError(f"channel {channel!r} does not support {missing[1]} notifications")


def _validate_channel_form_extras(
    schema: dict[str, Any], data: FormData | None, pages: list[FormPage] | None, wording: Wording | None
) -> None:
    """Deep-check the per-send form extras against the send's schema.

    The ONE validator the ask door runs (``check_form_data`` / ``check_form_pages`` /
    ``check_form_wording_fields``), never a second rule set: a bad prefill (unknown/ill-typed
    property, a per-send option list on a non-string property), a choice control no list came for, a
    page that omits/duplicates a property, or a ``wording.form.fields`` entry naming a property that
    is not declared or draws no choice list raises ``ValueError`` (→ 400). ``data``/``pages`` with
    no schema never reach here — the ``ChannelNotification`` presence rule refuses them loudly.
    """
    check_form_data(schema, data)
    if pages is not None:
        check_form_pages(schema, pages)
    if wording is not None and wording.form is not None and wording.form.fields:
        check_form_wording_fields(schema, data, wording.form.fields)


def _held_by_platform(item: MediaItem) -> bool:
    """Whether ``item`` is media this platform holds: an embedded picture, or a served reference."""
    return item.url.startswith(("data:image/", MEDIA_ROUTE_PREFIX))


async def prepare_channel_media(channel_obj: Channel, items: list[MediaItem]) -> list[MediaItem]:
    """The media ``items`` of one send, in order, in the form the reader of ``channel_obj`` fetches them by.

    An embedded picture is stored and named by its served reference. A served reference is handed as it is
    to a channel that declares ``fetches_media_from_this_deployment``, and made absolute against
    ``TAI_PUBLIC_BASE_URL`` for any other. Raises :class:`ChannelInputError` where that address is needed and
    not set, and for a picture the platform does not store. The result is the channel's alone, never kept.
    """
    if not any(_held_by_platform(item) for item in items):
        return items
    base_url = None
    if not getattr(channel_obj, "fetches_media_from_this_deployment", False):
        base_url = public_base_url_settings().base_url
        if base_url is None:
            raise ChannelInputError(
                f"a media this platform holds on a channel send requires {PUBLIC_BASE_URL_SETTING} to be set"
            )
    settings = interactions_settings()
    store = InteractionStore(settings.key_prefix)
    prepared: list[MediaItem] = []
    async with client_ctx(RedisClient, settings.redis) as r:
        # One item at a time: the list's own caps bound a message's ``media``, not its header with it.
        for item in items:
            try:
                prepared += await substitute_media(store, r, [item], settings.idle_ttl_seconds, base_url=base_url)
            except ValueError as exc:
                raise ChannelInputError(str(exc)) from exc
    return prepared


async def prepared_notification(channel_obj: Channel, notification: ChannelNotification) -> ChannelNotification:
    """``notification`` as ``channel_obj`` is handed it: its ``media`` and ``header`` prepared for the channel."""
    media = notification.media or []
    header = [] if notification.header is None else [notification.header]
    if not media and not header:
        return notification
    prepared = await prepare_channel_media(channel_obj, [*media, *header])
    return notification.model_copy(
        update={
            "media": prepared[: len(media)] if media else None,
            "header": prepared[-1] if header else None,
        }
    )


async def _record_feed(notification: ChannelNotification, address: Addressee | None) -> None:
    """Write the in-app feed record from a validated ``ChannelNotification``, as the acting principal and key.

    The single home for the field mapping the sink path and the channel
    path share — the record carries the same rich fields the channel receives
    (feed parity), ``media`` as the caller gave it.
    """
    await record_notification(
        notification.message,
        recipient=notification.recipient,
        address=address,
        owner=acting_principal(),
        key=acting_key(),
        media=notification.media,
        template=notification.template,
        options=notification.options,
        location=notification.location,
        sections=notification.sections,
        header=notification.header,
        footer=notification.footer,
        schema=notification.schema,
        data=notification.data,
        pages=notification.pages,
        wording=notification.wording,
    )


async def _trace_early_receipts(channel_obj: Channel, channel: str, outbound_ids: list[str]) -> None:
    """Post onto the send's trace each delivery receipt that landed before its ids were indexed to it.

    A receipt that lands before the send returns finds no trace index, and its flag is all that is
    left of it. Only a channel that confirms delivery by receipt has any, and only a conversations
    store holds the flags. Telemetry of an accepted send: a failed read is logged, never raised.
    """
    if not confirms_delivery_by_receipt(channel_obj) or conversations_settings().in_memory:
        return
    try:
        flags = await cache.get_conversations_manager().records.receipt_flags([(channel, pid) for pid in outbound_ids])
    except Exception:
        logger.warning(
            "the early delivery receipts of channel %r ids %r could not be read; the send succeeded, only their "
            "events on its trace are lost",
            channel,
            outbound_ids,
            exc_info=True,
        )
        return
    for provider_message_id, flag in zip(outbound_ids, flags, strict=True):
        if flag is not None:
            await record_send_receipt(channel, provider_message_id, flag.status, errors=flag.errors)


async def _send_with_telemetry(
    channel_obj: Channel,
    channel: str,
    notification: ChannelNotification,
    *,
    kept: ChannelNotification,
    address: ChannelAddress,
    route_name: str | None,
    claim: SendClaim,
) -> list[str]:
    """Send on the channel as a recorded send, inside the send-outcome monitoring span, and return its ids.

    The send is a ``notify`` send record of the conversation its participant is in (written
    before the send, completed from its outcome); a send outside any conversation goes out
    unrecorded. The record keeps ``kept``, the notification with its media in the platform's own
    form, never the form ``notification`` hands the channel. ``address`` is the pre-send address and
    ``route_name`` the route the send is made on, ``None`` for none. ``claim`` is
    the send's claim on the media it names, which the recorder settles once the record is written.

    Tier 1: one structured ``send:<channel>`` span around the single send seam (a no-op outside
    an ambient trace); on failure the span is marked ERROR with the typed detail and the error
    re-raised unchanged. Tier 2, AFTER the span closes SUCCESS-shaped: index each accepted id to
    this trace/span so a later out-of-band delivery receipt can be posted back onto this run,
    and post the receipts that landed before that index. The provider has already ACCEPTED the
    send, so this best-effort telemetry write is caught-and-logged, never raised — an
    interactions-Redis outage here must not raise a FALSE send failure (risking a double-send).
    An empty id list means accepted with no correlatable per-message id.
    """
    span_id: str | None = None

    async def send() -> SendOutcome:
        nonlocal span_id
        with send_span(channel, recipient=notification.recipient) as span:
            sent = await channel_obj.notify(notification)
            if span is not None:
                span_id = span.id
                if sent.message_ids:
                    span.update(output={"messaging.message.id": sent.message_ids})
        return sent

    outcome = await recorded_send(
        channel=channel,
        channel_obj=channel_obj,
        address=address,
        parts=[notification_part(kept)],
        sent_by="notify",
        send=send,
        bound=conversations_settings().delivery_send_timeout_seconds,
        claim=claim,
        route_name=route_name,
    )
    if outcome is None:
        raise RuntimeError(f"channel {channel!r} notify returned no outcome")
    outbound_ids = list(outcome.message_ids)
    if span_id is not None and outbound_ids:
        trace_id = active_trace_id()
        if trace_id is not None:
            try:
                await index_send(channel, outbound_ids, trace_id=trace_id, span_id=span_id)
            except Exception:
                logger.warning(
                    "send-receipt indexing failed for channel %r ids %r; the send succeeded, "
                    "only later delivery-receipt correlation is lost",
                    channel,
                    outbound_ids,
                )
            else:
                await _trace_early_receipts(channel_obj, channel, outbound_ids)
    return outbound_ids


async def notify_user(
    notification: ChannelNotification, *, channel: str | None = None, audience: str | None = None
) -> list[str]:
    """Notify a human of ``notification``, fire-and-forget.

    ``notification`` is the validated notification: its contract model has already refused a
    combination of its fields the contract forbids. With a named ``channel`` it is sent on that
    medium and the list of per-message ids the medium assigned the send is returned — the ids an
    out-of-band delivery receipt is later correlated back against; a return means the medium
    ACCEPTED it, not that a human saw it. One send attempt, no retry, no reply.

    With ``channel=None`` the notification is recorded to the internal notifications sink
    (Redis), which the Studio inbox reads back (returning an empty id list — an internal record
    has no medium-assigned id); the interactions Redis must be reachable or the write raises
    loudly (never a silent no-op).

    ``notification.recipient`` is an OPTIONAL per-call address (chat id, phone number, ...). On
    a named channel it is carried to the channel, which validates it against its operator
    allowlist; omitted, the channel sends to its operator-configured default recipient. With
    ``channel=None`` it is stored verbatim on the sink record.

    ``audience`` is the PRINCIPAL whose in-app inbox shows this, distinct from the recipient;
    the write clamp addresses an unset one by the writer's role. The in-app record is written
    REGARDLESS of whether a channel also delivers the message. A blank value, or one naming no
    principal, is rejected.

    The rich fields (``media``, ``template``, ``options``, ``location``, ``sections``,
    ``header``, ``footer``, ``schema``, ``data``, ``pages``, ``wording``) are recorded on the
    in-app feed record with ``media`` as the caller gave it; on a named channel the channel is
    handed the notification with its ``media`` and ``header`` prepared for its reader
    (:func:`prepare_channel_media`), in references which expire while the record stays. On the
    sink path they are stored as given (rendering them is the host inbox's own surface).
    ``form_tag`` is not written to the feed record — the feed has no submission door, so a tag there
    would correlate nothing.

    A ``media`` or ``header`` naming a media of this platform by its served reference is taken before
    the feed record: a pending upload of the acting principal becomes the send record's, so the channel
    that fetches it is served it. A send no record is written for (the sink path, an address with no
    conversation route) names only a media the platform holds, a pending upload refused.

    On a named channel each rich field needs the matching advertised capability
    (``supports_media_notifications``, ``supports_template_notifications``,
    ``supports_interactive_notifications`` for ``options`` and ``sections``,
    ``supports_location_notifications``, ``supports_form_notifications``; absent = unsupported):
    a field sent to a channel that does not advertise it is a ``NotImplementedError`` (the
    operation door maps it to a 501), never a send whose extra content silently vanishes.
    ``header``/``footer`` ride the already-gated choice surface and carry no gate of their own.
    The channel's OPTIONAL ``validate_template`` and ``validate_form_schema`` hooks then refuse a
    template or a form the channel could never render (a ``ValueError`` → 400), and a form's
    ``data``, ``pages`` and ``wording.form.fields`` are cross-checked against its ``schema`` by
    the ONE validator the ask door runs. Every check, the channel's resolving of the address among
    them, runs BEFORE the feed record, so a refused send leaves no phantom feed entry.

    A ``schema`` is CHANNEL-ONLY: a sink notification has no delivery vehicle and no submission
    door, so a schema with ``channel=None`` is refused loudly (a ``ValueError`` → 400) before
    any feed write.

    A form's moving dates (``today+N``) are written as the dates they are at this send, in the
    notification's ``time_zone``, else UTC, and the choices of a time in the one spelling an answer has.

    ``notification.sender_identity`` reaches the channel as set. Unset, a channel notification to
    the participant of the conversation the running work answers goes from that conversation's
    identity, on that conversation's route, exactly as its reply and an ask to that participant do,
    and any other from the channel's own configured identity. The operation door refuses a caller's
    value, and the resolved identity is not part of the in-app feed record.

    Raises ``ValueError`` for an unknown channel name, a blank or over-long ``audience``, a
    ``schema`` with ``channel=None`` or one the channel cannot render, a template the channel's
    hook refuses, or form extras that fail their schema; ``AudienceOutsidePersonError`` when a
    non-administrator addresses a principal outside their own person (the operation door maps
    it to a 403); ``BadRequestError`` (400) for a media that is unknown, expired or another's pending
    upload, or a pending upload on a send no record is written for; ``NotImplementedError`` when a
    channel cannot notify or does not advertise a field's capability; ``ChannelDeliveryError`` when
    a channel send fails or the connection of the send's route is refused; ``ChannelInputError`` when a
    channel permanently refuses the input's shape or a media this platform holds cannot be handed to it
    (:func:`prepare_channel_media`).
    Every failure propagates loudly — nothing is swallowed.
    """
    notification = message_with_dates_written(notification)
    if audience is not None and (not isinstance(audience, str) or not audience.strip()):
        raise ValueError("audience must be a non-empty identity")
    # ``audience`` becomes a per-identity Redis feed key and persists into the record,
    # so cap it before the clamp — symmetric with the message cap, so the two routing
    # values a caller supplies are both bounded. The clamp's own-identity fill is
    # platform data, not caller input, so it needs no cap.
    if audience is not None and len(audience) > NOTIFICATION_ADDRESS_MAX_CHARS:
        raise ValueError(f"audience must be at most {NOTIFICATION_ADDRESS_MAX_CHARS} characters, got {len(audience)}")
    if channel is None and notification.schema is not None:
        # A form notification NEEDS a channel: the sink has no delivery vehicle to render
        # the form and no submission door for the answers, so a feed entry carrying a
        # schema would be a form nobody can ever submit. Refused loudly (→ 400) before
        # any feed write — never stored and silently un-submittable.
        raise ValueError(
            "a form notification (schema) needs a named channel to render the form and receive the "
            "submission; the internal sink has neither"
        )
    if channel is None:
        # Internal sink path. Media is stored RAW — a ``data:`` image renders directly under the
        # inbox CSP — and is NOT substituted to a served reference here: the deployment-wide feed
        # key carries no TTL, so an inline image can never outlive a served-media key the way a
        # bounded interaction record's substituted reference is kept alive by its group horizon.
        address = await clamp_write_audience(audience)
        await open_send_claim(notification_media(notification), channel=None, resolve_address=None)
        await _record_feed(notification, address)
        return []
    channel_obj = resolve_channel(channel)
    # Capability gate, form validation and media rewrite all run BEFORE the feed record:
    # a refused rich send must leave no phantom feed entry.
    _guard_channel_capabilities(
        channel_obj,
        channel,
        media=notification.media,
        location=notification.location,
        template=notification.template,
        options=notification.options,
        sections=notification.sections,
        schema=notification.schema,
    )
    # The channel's own template and form checks, the same per-part check a conversation's
    # send admission runs: refused before any feed write or send.
    check_channel_part(
        channel_obj,
        message=notification.message,
        template=notification.template,
        schema=notification.schema,
        option_fields=option_fields_of(notification.data),
        time_zone=notification.time_zone,
    )
    if notification.schema is not None:
        _validate_channel_form_extras(notification.schema, notification.data, notification.pages, notification.wording)
    # The one write clamp reads the addressee's principal row, so it runs once every
    # argument and capability check passed, and before any store write or send.
    addressee = await clamp_write_audience(audience)
    route_name: str | None = None
    channel_notification = notification
    if notification.sender_identity is None:
        sender = await conversation_sender_identity(channel, notification.recipient)
        if sender is not None:
            route_name = sender.route_name
            channel_notification = notification.model_copy(update={"sender_identity": sender.sender_identity})
    address = await channel_obj.resolve_address(notification.recipient, channel_notification.sender_identity)
    channel_notification = await prepared_notification(channel_obj, channel_notification)
    # The notification lands in the in-app feed even on the channel path, matching ``ask``
    # (which always persists), on the feed its address gives as the sink path's does. The
    # record carries the rich fields the channel receives, with ``media`` as the caller gave
    # it, as the sink path stores it: a served reference minted for the channel expires
    # while the record stays.
    claim = await open_send_claim(
        notification_media(notification), channel=channel, resolve_address=resolved_address(address)
    )
    try:
        await _record_feed(notification, addressee)
        return await _send_with_telemetry(
            channel_obj,
            channel,
            channel_notification,
            kept=notification,
            address=address,
            route_name=route_name,
            claim=claim,
        )
    finally:
        await claim.release()
