"""The WhatsApp channel protocol adapter: ``deliver`` a question, ``notify`` a message, react to one."""

from __future__ import annotations

import logging
from collections.abc import Collection
from typing import Any, ClassVar

from pydantic import ValidationError
from redis.exceptions import RedisError
from tai42_contract.channels import (
    ChannelAddress,
    ChannelDelivery,
    ChannelDeliveryError,
    ChannelInputError,
    ChannelNotification,
    ChannelSettlement,
    ChannelTemplate,
    MessageReaction,
    ReplyWindow,
    SendOutcome,
)
from tai42_contract.conversations import ReplyTextDeclaration
from tai42_contract.interactions import CALLBACK_LINK_FORMATS

from tai42_channel_whatsapp.channel.asks import render_link, send_question
from tai42_channel_whatsapp.channel.forms import deliver_form, send_form_notification
from tai42_channel_whatsapp.channel.interactive import INTERACTIVE_BODY_MAX_CHARS, choice_of, guard_choice_label
from tai42_channel_whatsapp.channel.media import send_media_prelude
from tai42_channel_whatsapp.channel.notifications import send_notification
from tai42_channel_whatsapp.channel.recipients import canonical_wa_id, require_recipient, send_fenced_template
from tai42_channel_whatsapp.channel.send_order import MESSAGE_MAX_CHARS, await_previous_delivery, send_pieces
from tai42_channel_whatsapp.channel.template_params import parse_template_parameters
from tai42_channel_whatsapp.client import SentMessage, mark_read_typing, send_outcome, send_reaction
from tai42_channel_whatsapp.connection import CONNECTOR_ID, sending_identity, sending_number
from tai42_channel_whatsapp.control_texts import CONTROL_REPLY_TEXTS
from tai42_channel_whatsapp.correlation import (
    release_pending,
    release_pending_for,
    reserve_pending,
)
from tai42_channel_whatsapp.correlation import reply_window as pair_reply_window
from tai42_channel_whatsapp.endpoint_form_sidecar import drop_endpoint_form
from tai42_channel_whatsapp.flows import build_form_flow
from tai42_channel_whatsapp.flows_date_time import with_split_date_times
from tai42_channel_whatsapp.settings import whatsapp_settings

logger = logging.getLogger(__name__)


class WhatsAppChannel:
    """Satisfies the ``tai42_contract.channels.Channel`` protocol."""

    # This channel sends media (image/document/video/audio + link) and out-of-window
    # templates, shares a geographic location, renders a notification's tappable
    # options/sections as native reply buttons/list/cta_url (with a media header + footer),
    # and renders an ask-less form notification as a WhatsApp Flow; the central notify_user
    # (and conversation-delivery) capability guard reads these before dispatching each.
    supports_media_notifications: ClassVar[bool] = True
    supports_location_notifications: ClassVar[bool] = True
    supports_template_notifications: ClassVar[bool] = True
    supports_interactive_notifications: ClassVar[bool] = True
    supports_form_notifications: ClassVar[bool] = True
    # This channel renders a form ask as a WhatsApp Flow; the ask helper reads
    # this before handing a form delivery over.
    supports_form_delivery: ClassVar[bool] = True
    # This channel routes a reacting form's triggers back through its encrypted Flow data
    # endpoint; the ask helper reads this (on top of supports_form_delivery) before admitting a
    # REACTING form — one whose ask names a reaction_tool and carries reactions triggers — so a
    # reacting form is never delivered to a medium that cannot route its reactions.
    supports_form_reaction: ClassVar[bool] = True
    # This channel puts an emoji on a participant's message through react_to_message.
    supports_message_reactions: ClassVar[bool] = True
    # Meta dismisses the typing indicator after 25 s (or on the reply); the skeleton's
    # refresh loop re-asserts it under this lifetime until the answer is sent.
    # https://developers.facebook.com/docs/whatsapp/cloud-api/guides/mark-messages-as-read#typing-indicators
    working_signal_expiry_seconds: ClassVar[float] = 25.0
    # The conversation-delivery machine splits a long answer against this (an operator may override
    # it per deployment).
    max_message_chars: ClassVar[int] = MESSAGE_MAX_CHARS
    # A Cloud API accept is not placement: Meta keeps no order across a series of sends and reports
    # each message's delivery on the status webhook, which records it through record_delivery_status.
    # https://developers.facebook.com/docs/whatsapp/cloud-api/guides/send-messages
    confirms_delivery_by_receipt: ClassVar[bool] = True
    # A conversation route on this channel names a connection of this connector.
    connector_id: ClassVar[str] = CONNECTOR_ID
    # The replies a route on this channel may word beside the platform's.
    reply_texts: ClassVar[tuple[ReplyTextDeclaration, ...]] = CONTROL_REPLY_TEXTS

    def validate_template(self, template: ChannelTemplate) -> None:
        """Enforce this channel's template-parameter schema, before any send.

        The template's opaque ``parameters`` are parsed into this channel's own
        :class:`WhatsAppTemplateParameters` model (header media argument, body-text parameters,
        per-button runtime arguments) and mapped the same way ``send_template`` maps them; a shape
        this channel could never render to Meta's template components raises ``ValueError``, so an
        unmappable template is refused up front instead of failing at delivery.
        """
        try:
            parse_template_parameters(template.parameters)
        except (ValidationError, ValueError) as exc:
            raise ValueError(f"invalid WhatsApp template parameters: {exc}") from exc

    def validate_form_schema(self, schema: dict[str, Any], question: str, option_fields: Collection[str]) -> None:
        """Enforce this channel's form-schema limits at ask-time, before any state is written.

        The reserved ``flow_token`` property (Meta's own correlation
        key) — and every subset rule the Flow mapping enforces — is refused here as
        a ``ValueError``, so a schema the delivery path could never render is
        rejected up front instead of persisting a question that only fails at
        delivery. ``build_form_flow`` is the single mapping definition — the builder
        that actually sends is the one that refuses; a delivery-time
        ``ChannelInputError`` becomes the ask-time ``ValueError``. The Flow body is
        ``interactive.body.text``, capped by Meta at ``INTERACTIVE_BODY_MAX_CHARS``,
        so an over-long ``question`` is refused here too. ``option_fields`` are the fields whose
        choice list comes with the send: the Flow is built with them, as the send builds it.
        """
        if len(question) > INTERACTIVE_BODY_MAX_CHARS:
            raise ValueError(f"form question exceeds {INTERACTIVE_BODY_MAX_CHARS} characters")
        try:
            build_form_flow(schema, option_fields=set(option_fields))
        except ChannelInputError as exc:
            raise ValueError(str(exc)) from exc

    async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> ChannelAddress:
        """The ``phone_number_id`` a send goes out from and the address its recipient is kept under.

        The number is ``sender_identity``'s connection, else the default connection
        (``CHANNEL_WHATSAPP_DEFAULT_CONNECTION``; unset → :class:`ChannelDeliveryError`); a refused
        or missing connection raises :class:`ChannelAddressError`, and so does no ``recipient``, as
        this channel has no default one. The address is ``recipient`` as :func:`canonical_wa_id`
        spells it; a completed send reports the one Meta echoes, which may still differ. The
        template recipient fence reads the contact store, so it runs at send time, never here.
        """
        address = canonical_wa_id(require_recipient(recipient))
        number = await sending_number(sender_identity)
        return ChannelAddress(our_identity=number.phone_number_id, address=address)

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        """Push the question to its recipient, from the number its sender names.

        The recipient is sent to as given and kept under its one address
        (:func:`canonical_wa_id`), the one a reply names its sender by. The question
        is a freeform send, so the recipient is required but not allowlist-fenced
        (Meta's 24-hour window is the fence). An ask already past its deadline is
        refused loudly for every format before any reservation or
        send. Any accompanying display ``media`` is sent FIRST — each ``image`` as
        its own image message and any ``link`` items as a text line-block, the same
        per-item send ``notify`` uses — so the question (carrying any tappable
        widget) stays the last, actionable message, sent once the medium reports the
        media delivered; a media failure raises before any reservation. A question's options
        render in their native shape (buttons/list/numbered text); the reservation
        carries the ask's options and interaction id so an interactive tap resolves
        back to the exact option text. Returns the :class:`SendOutcome` of every
        message sent, the media first.
        """
        to = require_recipient(delivery.recipient)
        address = canonical_wa_id(to)
        number = await sending_number(delivery.sender_identity)

        # Display media rides ahead of the question — sent before any reservation, so
        # a media failure raises with nothing reserved.
        sent: list[SentMessage] = []
        if delivery.media:
            sent = await send_media_prelude(number, to, list(delivery.media))
            await await_previous_delivery(sent)

        if delivery.answer_format in CALLBACK_LINK_FORMATS:
            # Tier-1: answered via the callback link, so no correlation is stored.
            sent.extend(await send_pieces(number, to, render_link(delivery)))
            return send_outcome(number, sent)

        if delivery.answer_format == "form":
            sent.append(await deliver_form(number, address, to, with_split_date_times(delivery)))
            return send_outcome(number, sent)

        # The list-opening button carries the caller's ``wording.choice.label``; refuse
        # an over-cap label loudly BEFORE the reservation and any send, regardless of the shape the
        # options end up rendering as (buttons / list / numbered text).
        choice = choice_of(delivery)
        guard_choice_label(choice.label if choice is not None else None)

        # Reserve before send: a fast reply's webhook can beat the send response,
        # and this enforces one-pending-per-pair before any network cost. The reservation
        # carries the ask's digression policy, which the shared answer ladder reads off it.
        await reserve_pending(
            phone_number_id=number.phone_number_id,
            wa_id=address,
            callback_url=delivery.callback_url,
            timeout_at=delivery.timeout_at,
            options=delivery.options,
            interaction_id=delivery.interaction_id,
            on_mismatch=delivery.on_mismatch,
        )
        try:
            sent.extend(await send_question(number, to, delivery))
        except Exception:
            # Send failed — free the pair instead of holding it until its TTL.
            await release_pending(phone_number_id=number.phone_number_id, wa_id=address)
            raise
        return send_outcome(number, sent)

    async def settle(self, settlement: ChannelSettlement) -> None:
        """Release what this channel kept for a delivered question that ended, whatever its end.

        The pair's pending reservation is dropped only while it is still held for
        ``settlement.interaction_id`` (a newer ask's hold on the same pair stays), and an
        endpoint-driven form's data-endpoint sidecar is deleted. The pair is the one ``deliver``
        reserved: the number the question went out from, read whether or not its connection is still
        served, and the recipient's one address. A settlement with no recipient holds nothing, since
        ``deliver`` refuses a missing recipient before any reservation. Idempotent, and a no-op
        when nothing is held (a link-answered format never reserved). The medium shows no settled
        state: the question already in the chat is left as it is. A store fault raises a retryable
        :class:`ChannelDeliveryError`.
        """
        if settlement.recipient is None:
            return
        phone_number_id = await sending_identity(settlement.sender_identity)
        address = canonical_wa_id(settlement.recipient)
        try:
            released = await release_pending_for(phone_number_id, address, settlement.interaction_id)
            await drop_endpoint_form(settlement.interaction_id)
        except RedisError as exc:
            raise ChannelDeliveryError(
                f"could not release the settled question {settlement.interaction_id}: {exc}", retryable=True
            ) from exc
        logger.info(
            "settled question %s (%s): %s",
            settlement.interaction_id,
            settlement.end,
            "released the pair's reservation" if released else "no reservation held for it",
        )

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        """Send one fire-and-forget message; raise ``ChannelDeliveryError`` on any failure.

        Returns the :class:`SendOutcome`: the sending ``phone_number_id``, the ``wa_id`` Meta
        resolved the recipient to, and every ``wamid`` the Cloud API assigned, in send order.

        No reply is expected, so nothing touches the correlation store. Exactly one
        send attempt per part (a plain return means Meta ACCEPTED it, not that a
        human saw it). ``sender_identity`` set → send FROM that ``phone_number_id``'s
        connection; unset → from the default connection. When
        ``template`` is set the send is the out-of-window template (recipient
        allowlist-or-known-contact); when ``schema`` is set the send is an ask-less
        FORM — any media as the prelude, then a WhatsApp Flow whose body is the
        message and whose flow token names no question (a submission
        enters the conversation as a structured visitor message; nothing is
        reserved); otherwise the freeform body plus any tappable ``options`` (native
        reply buttons/list — a tap enters the conversation as a visitor message) and
        any media parts (freeform recipient unfenced). The recipient is always
        required.
        """
        to = require_recipient(notification.recipient)
        number = await sending_number(notification.sender_identity)

        if notification.template is not None:
            sent = await send_fenced_template(
                whatsapp_settings(), number, canonical_wa_id(to), to, notification.template
            )
        elif notification.schema is not None:
            sent = await send_form_notification(number, canonical_wa_id(to), to, with_split_date_times(notification))
        else:
            sent = await send_notification(number, to, notification)
        return send_outcome(number, sent)

    async def reply_window(self, *, recipient: str, sender_identity: str | None = None) -> ReplyWindow:
        """Meta's 24-hour customer service window for ``recipient`` on one number.

        The number is resolved exactly as ``notify`` resolves it, a refusal raised as ``notify``
        raises it. ``open`` carries the close time (the participant's latest message + 24 hours);
        ``closed`` means no participant message in the last 24 hours. Meta's 131047 rejection of a
        send outside the window stays final.
        """
        number = await sending_number(sender_identity)
        return await pair_reply_window(number.phone_number_id, canonical_wa_id(recipient))

    async def react_to_message(self, reaction: MessageReaction) -> None:
        """Put one emoji on the participant's message, from the number ``reaction.sender_identity`` names.

        A return means Meta accepted the reaction; one it does not deliver after that is reported by a
        ``failed`` status. Meta's refusal of a value of the request raises :class:`ChannelInputError`,
        any other failure :class:`ChannelDeliveryError`.
        """
        number = await sending_number(reaction.sender_identity)
        await send_reaction(number, reaction.recipient, reaction.medium_message_id, reaction.emoji)

    async def signal_working(
        self,
        *,
        recipient: str,  # noqa: ARG002 - passed by keyword; the message's id alone names the chat
        sender_identity: str | None = None,
        medium_message_id: str | None = None,
        active: bool = True,
    ) -> None:
        """Assert the "working-on-it" typing indicator against the participant's newest message.

        Meta ties the typing indicator to the mark-as-read request for a specific
        inbound ``wamid`` and offers no explicit stop — it dismisses on the reply or
        after 25 s — so ``active=False`` is a documented no-op. ``medium_message_id`` is
        the participant's newest WhatsApp message as the platform recorded it, whatever
        resumed the run. With none (the participant wrote nothing within the retention,
        as on a conversation the operator started) there is no message to attach typing
        to, so the call returns quietly. Otherwise it resolves the sending number exactly
        as ``notify`` does (``sender_identity``'s connection, else the default one) and
        re-sends the combined read+typing body (re-marking read is idempotent). A send
        failure raises ``ChannelDeliveryError`` for the caller's refresh loop to log
        and count.
        """
        if not active:
            return
        if medium_message_id is None:
            return
        await mark_read_typing(await sending_number(sender_identity), medium_message_id)
