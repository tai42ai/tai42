"""The Twilio channel: ``deliver`` sends one question, ``notify`` sends one fire-and-forget message.

Tier-1 formats (``confirm``, ``external``) carry the callback_url as a tappable
link and store NO correlation — the human answers via the callback door; confirm
MUST take this path (the door accepts only the link-tap bool). Tier-2 (``text``,
``select``) expect a typed SMS reply matched through the correlation store; the
reservation is written BEFORE the send so a reply racing the send response is
still matchable, and a failed send releases the reservation and raises.

A send goes out from a Twilio number's connection, with that connection's credential: the one of the
``sender_identity``, else the default connection. A text past ``max_message_chars`` goes out in
pieces, in order; between the messages of one send the channel holds for the previous one's delivery
receipt.

WhatsApp (``whatsapp:``-prefixed pair): a freeform ``Body`` is accepted only
inside Twilio's 24-hour customer-service window, else Twilio rejects with error
63016 as a ``ChannelDeliveryError``. ``reply_window`` reports that window per pair
(from each inbound's receive time); an SMS pair has none.

Media (:class:`MediaItem`) rides ``deliver`` and ``notify`` as MMS/WhatsApp media,
degraded honestly per kind to the text-first medium:

* ``image``/``video``/``audio`` — a renderable media bubble: each attaches as a Twilio
  ``MediaUrl`` (a public https url Twilio fetches). An SMS address gets them all with the
  first message (the carrier applies its own per-type fallback); a ``whatsapp:`` address gets
  each as a message of its own with no body, before the text, since a WhatsApp message carries
  one media object and drops a body sent beside a video or an audio. An inline ``data:`` image is
  unrenderable BY NATURE — Twilio fetches a url, not inline bytes — and raises
  :class:`~tai42_contract.channels.ChannelInputError` before any send.
* ``document`` — appended to the ``Body`` as a ``filename: url`` line (its
  suggested download name, which a ``MediaUrl`` cannot carry, followed by the link).
  MMS document rendering is carrier-unreliable, so a named tappable link is the
  honest, readable degradation over an attachment whose name would be lost.
* ``link`` — appended to the ``Body`` as a ``caption: url`` line (SMS carries no rich
  link unfurling; the human taps through).

HONEST CEILING — interactive / location / template / form: an SMS/MMS message has no
tappable buttons, no native map pin, no pre-approved template component model, and no
fillable form. So this channel advertises ONLY ``supports_media_notifications`` and
declares NONE of ``supports_interactive_notifications`` /
``supports_location_notifications`` / ``supports_template_notifications`` /
``supports_form_notifications`` / ``supports_form_delivery``. The platform's central
capability guard (``notify_user`` and the conversations delivery executor) therefore
REFUSES a notification carrying options, sections, a location, a template, or a form
before it ever reaches this channel — a header/footer rides an interactive surface and
is refused transitively — rather than letting the channel fake an affordance the medium
lacks or silently drop the content. The one new-vocabulary surface that reaches this
channel is ``media`` (above). A ``select`` ASK still renders its options as numbered
``Body`` lines and the human answers by TYPING one option (the typed reply is
taken verbatim as the question's answer and checked against the option set) — the
medium's honest ceiling, a real text-reply mapping, never a fake button
affordance. Authored option ids never round-trip over SMS: an inbound text matches by
its TEXT, so any author-set id is dropped rather than echoed back.

The recipient allowlist governs ask deliveries; a bridge reply carries a
``sender_identity`` and goes solely to the address that initiated the
conversation, bypassing the allowlist.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar

from redis.exceptions import RedisError
from tai42_contract.app import tai42_app
from tai42_contract.channels import (
    ChannelAddress,
    ChannelAddressError,
    ChannelDelivery,
    ChannelDeliveryError,
    ChannelInputError,
    ChannelNotification,
    ChannelSettlement,
    ReplyWindow,
    SendOutcome,
)
from tai42_contract.interactions import CALLBACK_LINK_FORMATS
from tai42_contract.interactions.models import MediaItem, MediaKind
from tai42_kit.conversations.message_split import split_message

from tai42_channel_twilio.channel_door import CHANNEL_NAME, CONNECTOR_ID, status_callback_url
from tai42_channel_twilio.client import send_message
from tai42_channel_twilio.connection import TwilioAccount, default_number, sending_account
from tai42_channel_twilio.correlation import (
    WHATSAPP_ADDRESS_PREFIX,
    release_pending,
    release_pending_for,
    reserve_pending,
)
from tai42_channel_twilio.correlation import reply_window as pair_reply_window
from tai42_channel_twilio.settings import TwilioSettings, require_delivery_setting, twilio_settings

logger = logging.getLogger(__name__)

# The media kinds that ride as an MMS ``MediaUrl`` attachment — a renderable media bubble
# Twilio fetches and delivers. A ``document`` is deliberately NOT here (its suggested
# filename cannot ride a MediaUrl, so it degrades to a named Body line) and neither is a
# ``link`` (a labelled anchor, never an attachment).
_MMS_MEDIA_KINDS = frozenset({MediaKind.IMAGE, MediaKind.VIDEO, MediaKind.AUDIO})

# The most characters Twilio takes in one message's ``Body``.
_MAX_MESSAGE_CHARS = 1600

# The default line carrying the tappable callback link on a Tier-1 ask; the caller's
# ``wording.lines.answer_link`` replaces it. The ``{url}`` token is filled with the
# callback url by a plain substitution.
_ANSWER_LINK_LINE = "Answer here: {url}"

# The default hint under the numbered options of a Tier-2 ask that lists choices (a
# ``select`` answer set, or a ``text`` ask's suggested replies); the caller's
# ``wording.choice.reply_hint`` replaces it.
_CHOICE_REPLY_HINT = "Reply with the text of one option."


@dataclass(frozen=True, slots=True)
class _Message:
    """One Twilio message of a send."""

    body: str = ""
    media_urls: Sequence[str] = ()


def _text_media_lines(media: list[MediaItem] | None) -> list[str]:
    """The ``link`` and ``document`` media items rendered as labelled ``Body`` lines.

    SMS/MMS carries no rich link card, and a Twilio ``MediaUrl`` cannot carry a document's
    suggested download name — so a ``link`` rides as ``caption: url`` (the anchor the human
    taps) and a ``document`` as ``filename: url`` (its download name preserved as a tappable
    link; MMS document rendering is carrier-unreliable, so a named link is the honest
    degradation). ``image``/``video``/``audio`` ride as MMS ``MediaUrl`` instead (see
    :func:`_media_urls`).
    """
    lines: list[str] = []
    for item in media or []:
        if item.kind is MediaKind.LINK:
            lines.append(f"{item.caption}: {item.url}" if item.caption else item.url)
        elif item.kind is MediaKind.DOCUMENT:
            label = item.filename or item.caption
            lines.append(f"{label}: {item.url}" if label else item.url)
    return lines


def _media_urls(media: list[MediaItem] | None) -> list[str]:
    """The ``image``/``video``/``audio`` items' urls to attach as ``MediaUrl``.

    The binary media Twilio fetches from a public url and delivers as a media bubble. Refuses an
    inline ``data:`` image (only ``image`` may carry one; Twilio fetches a public url, an inline
    data URI has none) before any send. ``link``/``document`` ride as ``Body`` text lines instead
    (see :func:`_text_media_lines`).
    """
    urls: list[str] = []
    for item in media or []:
        if item.kind in _MMS_MEDIA_KINDS:
            if item.url.startswith("data:"):
                raise ChannelInputError(
                    "twilio cannot attach an inline data: image; MMS MediaUrl requires a public https url "
                    f"(caption={item.caption!r})"
                )
            urls.append(item.url)
    return urls


def _compose(text: str, media: list[MediaItem] | None, to: str) -> list[_Message]:
    """The messages that carry ``text`` and the ``image``/``video``/``audio`` items to ``to``, in send order.

    An SMS address gets every item with the text's first piece; a ``whatsapp:`` address gets each
    item as a message of its own, then the text. ``text`` may be empty for a media-only send.
    """
    media_urls = _media_urls(media)
    bodies = split_message(text, _MAX_MESSAGE_CHARS) if text else []
    if to.startswith(WHATSAPP_ADDRESS_PREFIX):
        return [*(_Message(media_urls=[url]) for url in media_urls), *(_Message(body) for body in bodies)]
    first, *rest = bodies or [""]
    return [_Message(first, media_urls), *(_Message(body) for body in rest)]


def _render_question(delivery: ChannelDelivery) -> str:
    """The SMS body for a Tier-2 ask (``text`` or ``select``).

    Carries the question, any ``link``/``document`` media as labelled lines, plus
    numbered options (a select answer set, or a text ask's suggested replies) the
    human answers by typing one. The hint under the numbered options is the caller's
    ``wording.choice.reply_hint`` when set, else :data:`_CHOICE_REPLY_HINT`.
    """
    lines = [delivery.question, *_text_media_lines(delivery.media)]
    if delivery.options:
        lines.extend(f"{index}. {option}" for index, option in enumerate(delivery.options, start=1))
        choice = delivery.wording.choice if delivery.wording is not None else None
        reply_hint = choice.reply_hint if choice is not None else None
        lines.append(reply_hint or _CHOICE_REPLY_HINT)
    return "\n".join(lines)


def _render_link(delivery: ChannelDelivery) -> str:
    """The SMS body for a Tier-1 ask (``confirm`` or ``external``).

    Carries the question, any ``link``/``document`` media as labelled lines, then
    the tappable callback link. The link line is the caller's
    ``wording.lines.answer_link`` when set, else :data:`_ANSWER_LINK_LINE`, with the
    ``{url}`` token filled by a plain substitution.
    """
    link_wording = delivery.wording.lines if delivery.wording is not None else None
    answer_link = link_wording.answer_link if link_wording is not None else None
    link_line = (answer_link or _ANSWER_LINK_LINE).replace("{url}", delivery.callback_url)
    lines = [delivery.question, *_text_media_lines(delivery.media), "", link_line]
    return "\n".join(lines)


def _render_notification(notification: ChannelNotification) -> str:
    """The text of a notification: its message, then any ``link``/``document`` media as labelled lines.

    A blank message is a media-only send and leaves the lines alone, empty when there are none.
    """
    text_lines = _text_media_lines(notification.media)
    if not notification.message.strip():
        return "\n".join(text_lines)
    return "\n".join([notification.message, *text_lines])


def _target_number(settings: TwilioSettings, requested: str | None) -> str:
    """The "To" number an address names: ``requested`` when set, else ``CHANNEL_TWILIO_DEFAULT_RECIPIENT``.

    The address resolution alone, with no send fence — shared by every outbound send and by a
    settle, so a settle releases the very pair its delivery reserved. No requested number
    and no default is a :class:`ChannelAddressError`.
    """
    if requested is not None:
        return requested
    if not settings.default_recipient:
        raise ChannelAddressError("Twilio channel is not configured: set CHANNEL_TWILIO_DEFAULT_RECIPIENT.")
    return settings.default_recipient


def _resolve_target(settings: TwilioSettings, requested: str | None) -> str:
    """The destination "To" number for an outbound send.

    A caller-requested recipient must be on ``CHANNEL_TWILIO_ALLOWED_RECIPIENTS``
    or is refused loudly with a :class:`ChannelAddressError` (fail closed); no requested
    recipient uses the operator-set ``CHANNEL_TWILIO_DEFAULT_RECIPIENT`` (no allowlist check).
    """
    if requested is not None and requested not in set(settings.allowed_recipients):
        raise ChannelAddressError(
            f"recipient {requested!r} is not on CHANNEL_TWILIO_ALLOWED_RECIPIENTS; refusing to send"
        )
    return _target_number(settings, requested)


class TwilioChannel:
    """Satisfies the ``tai42_contract.channels.Channel`` protocol.

    Advertises ``supports_media_notifications`` (real MMS/WhatsApp media: ``image``/
    ``video``/``audio`` as ``MediaUrl`` attachments, ``document``/``link`` as labelled
    ``Body`` lines). It advertises NO other capability flag: an SMS/MMS message has no
    tappable buttons, native map pin, template component model, or fillable form, so
    ``supports_interactive_notifications`` / ``supports_location_notifications`` /
    ``supports_template_notifications`` / ``supports_form_notifications`` /
    ``supports_form_delivery`` are all absent. The platform's capability guard then refuses
    a notification carrying options, sections, a location, a template, or a form (and a
    header/footer transitively) BEFORE it reaches this channel — no fake affordance, no
    silent drop. A ``select`` ask's options still render as numbered ``Body`` lines answered
    by a typed reply (the honest medium ceiling).
    """

    connector_id: ClassVar[str] = CONNECTOR_ID
    supports_media_notifications: ClassVar[bool] = True
    # SMS and WhatsApp-over-Twilio carry no typing indicator, so this channel
    # emits no working-on-it signal.
    working_signal_expiry_seconds: ClassVar[None] = None
    # The conversation-delivery machine splits a long answer against it (an operator may
    # override it per deployment); this channel splits every text it composes against it.
    max_message_chars: ClassVar[int] = _MAX_MESSAGE_CHARS
    # A send returns once Twilio queued the message; its delivery arrives later on the status
    # webhook, which records it through record_delivery_status.
    confirms_delivery_by_receipt: ClassVar[bool] = True

    def __init__(self, *, mount_base: str) -> None:
        """Keep the mount path every send's ``StatusCallback`` is built on."""
        self._mount_base = mount_base

    async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> ChannelAddress:
        """The "From" and "To" numbers a send with these values goes from and to.

        ``sender_identity`` set → its connection's number, to ``recipient`` as given (the recipient
        allowlist not consulted: a bridge reply goes to the address that initiated the
        conversation) or ``CHANNEL_TWILIO_DEFAULT_RECIPIENT``; unset → the default connection's
        number, with ``_resolve_target``'s allowlist enforced. The numbers are the ones the inbound
        webhook passes as ``To`` and ``From``, verbatim (a ``whatsapp:`` prefix included). An
        unresolvable recipient, and a connection that is absent or refused, raise
        :class:`ChannelAddressError`; an unset ``CHANNEL_TWILIO_DEFAULT_CONNECTION`` raises
        :class:`ChannelDeliveryError`.
        """
        account, target = await self._resolve(recipient, sender_identity)
        return ChannelAddress(our_identity=account.number, address=target)

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        """Resolve the account and the "To" number, then push the question; returns its outcome.

        Recipient policy is ``resolve_address``'s (fail closed on an unlisted request). A question
        longer than one message goes out in pieces, its options or its link at the end. The outcome
        carries every message's ``MessageSid``, in send order. A failure at any message, a FAILED
        receipt between two of them included, stops the rest, frees the pair and raises.
        """
        account, target = await self._resolve(delivery.recipient, delivery.sender_identity)
        status_callback = self._status_callback(account)
        link_answered = delivery.answer_format in CALLBACK_LINK_FORMATS
        text = _render_link(delivery) if link_answered else _render_question(delivery)
        messages = _compose(text, delivery.media, target)

        if link_answered:
            # Tier-1: answered via the callback link, so no correlation is stored.
            return await self._send(account, target, messages, status_callback)

        # Reserve before send: a fast reply's webhook can beat the send response,
        # and this enforces one-pending-per-pair before any network cost.
        await reserve_pending(
            twilio_number=account.number,
            human_number=target,
            callback_url=delivery.callback_url,
            interaction_id=delivery.interaction_id,
            timeout_at=delivery.timeout_at,
            on_mismatch=delivery.on_mismatch,
            wording=delivery.wording,
        )
        try:
            return await self._send(account, target, messages, status_callback)
        except Exception:
            # Send failed — free the pair instead of holding it until its TTL.
            await release_pending(twilio_number=account.number, human_number=target)
            raise

    async def settle(self, settlement: ChannelSettlement) -> None:
        """Release what this channel kept for a delivered question that ended, whatever its end.

        The pair's pending reservation is dropped only while it is still held for
        ``settlement.interaction_id`` (a newer ask's hold on the same pair stays). The pair is the
        one ``deliver`` reserved: the settlement's ``sender_identity``, or the default connection's
        number when none was named, and the recipient, or ``CHANNEL_TWILIO_DEFAULT_RECIPIENT`` when
        none was named. A settle sends nothing, so neither the allowlist nor the connection's state
        is asked: what was delivered before either changed is still released. Idempotent, and a
        no-op when nothing is held (a link-answered format never reserved). The medium shows no
        settled state: the question already sent is left as it is. A store fault raises a retryable
        :class:`ChannelDeliveryError`.
        """
        from_number = settlement.sender_identity if settlement.sender_identity is not None else await default_number()
        target = _target_number(twilio_settings(), settlement.recipient)
        try:
            released = await release_pending_for(from_number, target, settlement.interaction_id)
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

    async def reply_window(self, *, recipient: str, sender_identity: str | None = None) -> ReplyWindow:
        """WhatsApp's 24-hour customer service window for ``recipient``; ``none`` for an SMS number.

        A ``whatsapp:`` recipient reads the pair with ``sender_identity`` as the Twilio number,
        else the default connection's (absent, refused or unset raises :class:`ChannelDeliveryError`,
        as ``deliver`` does): ``open`` carries the close time (the latest inbound's first receipt + 24
        hours, in whole seconds), ``closed`` means no inbound in the last 24 hours. Any other recipient is an SMS
        number, which has no window. Twilio's 63016 rejection of a send outside the window stays
        final.
        """
        if not recipient.startswith(WHATSAPP_ADDRESS_PREFIX):
            return ReplyWindow(state="none", closes_at=None)
        from_number = sender_identity if sender_identity is not None else (await sending_account(None)).number
        return await pair_reply_window(from_number, recipient)

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        """Send one fire-and-forget notification; raise ``ChannelDeliveryError`` on any failure.

        Returns the outcome: the "From" and "To" numbers and the ``MessageSid`` of every message it
        took, in send order. No reply is expected, so nothing touches the correlation store. Each
        message gets exactly one send attempt (a plain return means Twilio ACCEPTED it, not that a
        human saw it). The numbers are ``resolve_address``'s for the notification's recipient and
        ``sender_identity``. WhatsApp freeform sends obey the 24-hour window (error 63016 →
        ``ChannelDeliveryError``).
        """
        account, target = await self._resolve(notification.recipient, notification.sender_identity)
        status_callback = self._status_callback(account)
        messages = _compose(_render_notification(notification), notification.media, target)
        return await self._send(account, target, messages, status_callback)

    async def _resolve(self, recipient: str | None, sender_identity: str | None) -> tuple[TwilioAccount, str]:
        """The account a send goes out from and the "To" number it goes to."""
        settings = twilio_settings()
        if sender_identity is not None:
            target = _target_number(settings, recipient)
        else:
            target = _resolve_target(settings, recipient)
        return await sending_account(sender_identity), target

    def _status_callback(self, account: TwilioAccount) -> str:
        """The address Twilio posts the status of ``account``'s messages to, under the deployment's public address."""
        public_base = require_delivery_setting(tai42_app.http.public_base_url(), "TAI_PUBLIC_BASE_URL")
        return status_callback_url(f"{public_base}{self._mount_base}", account.number)

    async def _send(
        self, account: TwilioAccount, to: str, messages: Sequence[_Message], status_callback: str
    ) -> SendOutcome:
        """Send ``messages`` in order, each after the previous one is reported delivered or the receipt wait ends."""
        sids: list[str] = []
        for message in messages:
            if sids:
                await tai42_app.conversations.await_delivery(CHANNEL_NAME, sids[-1])
            sids.append(
                await send_message(
                    account,
                    to=to,
                    body=message.body,
                    status_callback=status_callback,
                    media_urls=message.media_urls,
                )
            )
        return SendOutcome(our_identity=account.number, address=to, message_ids=sids)
