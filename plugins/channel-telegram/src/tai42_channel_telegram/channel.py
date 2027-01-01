"""The Telegram :class:`~tai42_contract.channels.Channel`.

Its accounts are Telegram bots, each a connection of the plugin's connector. A send goes out as
the bot its ``sender_identity`` names, to the recipient verbatim; one naming none goes out as the
default connection's bot (``CHANNEL_TELEGRAM_DEFAULT_CONNECTION``), and its recipient must be on
``CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS`` (fail closed), else it is the operator-set
``CHANNEL_TELEGRAM_DEFAULT_RECIPIENT``. A refused connection, like every other failure of a send,
raises :class:`~tai42_contract.channels.ChannelDeliveryError`. Each message is ONE Bot API call: the
Bot API has no idempotency key, so a failed one raises, and once a message of a send is out no
failure of that send is retryable, since a fresh attempt would send it again.

Media (:class:`MediaItem`) rides both ``deliver`` and ``notify`` as a display enhancement. Each FILE
item is its own message, uploaded under its name by kind — ``image`` → ``sendPhoto``, ``document`` →
``sendDocument``, ``video`` → ``sendVideo``, ``audio`` → ``sendAudio``, the item's caption riding
along — and each ``link`` item is appended to the text body as a labelled line. A ``data:`` image
raises :class:`~tai42_contract.channels.ChannelInputError`.

The interactive notification vocabulary maps onto native Bot API affordances:

* ``options`` — a flat list of :class:`~tai42_contract.channels.ReplyOption` /
  :class:`~tai42_contract.channels.LinkOption`. A reply option renders as an inline
  keyboard callback button (a tap submits its text); a link option renders as a native
  inline url button (a tap opens its url, no message).
* ``sections`` — Telegram has NO native sectioned list, so it degrades cleanly: each
  section's rows render as callback buttons grouped in section order, and each section
  title renders as a text header line above the keyboard.
* ``header`` — a single display-media item above an interactive message. It rides the
  standard composition: the media is sent with the body as its CAPTION and the keyboard
  attached (``sendPhoto``/``sendDocument``/``sendVideo``/``sendAudio`` carrying
  ``reply_markup``) when the body fits Telegram's caption cap; a longer body degrades to
  a separate media message followed by the text-plus-keyboard message.
* ``footer`` — a short trailing line, rendered as a muted italic line under the body
  (``parse_mode=HTML`` is used only when a footer is present, so a plain interactive send
  is unchanged).
* ``location`` — ``sendVenue`` when BOTH a name and an address are present (Telegram's venue
  send requires a title AND an address), else ``sendLocation``, followed by the lone name or
  address as a text message.
* ``template`` / ``schema`` (ask-less form) notifications are NOT supported: Telegram has
  no vendor-template concept, and an ask-less form has no callback sink for a webview to
  post to, so the channel advertises neither capability flag and ``notify_user`` refuses
  the matching send up front.

A reply-option button's ``callback_data`` is the option's AUTHOR-SET id sent verbatim on
the wire when it is set and fits Telegram's 64-byte cap (the tap echoes it back); otherwise
a channel-minted token (the option's index, or a short hash when that index collides with
an author-set id on another button) — the same per-anchor side-record mapping the channel
already keeps for taps resolves either token back to the exact option. The record ALSO
keeps the author-set id and description independently of the wire token, so a bridged tap
surfaces them as ``params.reply_id`` / ``params.reply_description`` (see ``inbound``).

Tier-2 (``text``/``select``) with no inline keyboard carries
``reply_markup: {force_reply: true}`` so the reply arrives with
``reply_to_message``; the ``message_id -> callback_url`` mapping is stored before
``deliver`` returns so the inbound door can route the answer, and ``settle`` releases it
when the question ends at another door. That stored
:class:`~tai42_contract.channels.Correlation` carries the ask's ``on_mismatch`` policy,
so the shared answer ladder honours it when a reply lands off-format. Tier-1
(``confirm``/``external``) carries a tappable URL button to the callback door
instead — no correlation, no inbound involvement. ``form`` carries a **web_app**
button to the same callback door: it opens the schema-rendered callback page as an
in-chat webview and the page POSTs the answer straight to the door, so like Tier-1
there is no correlation and nothing arrives on the inbound route.

A question longer than one message goes in pieces, the last one carrying its controls.

``react_to_message`` puts one emoji on a participant's message (``setMessageReaction``).

Error text never includes the request URL — the bot token is embedded in it.
"""

from __future__ import annotations

from collections.abc import Awaitable
from typing import Any, ClassVar

from tai42_contract.channels import (
    ChannelAddress,
    ChannelAddressError,
    ChannelDelivery,
    ChannelDeliveryError,
    ChannelNotification,
    ChannelSettlement,
    Correlation,
    MessageReaction,
    SendOutcome,
)
from tai42_contract.interactions import CALLBACK_LINK_FORMATS
from tai42_contract.interactions.models import MediaItem
from tai42_kit.conversations.message_split import split_message
from tai42_kit.conversations.pending_reply import PendingReplyExistsError, reply_lifetime_seconds

from tai42_channel_telegram.client import call_method, send_chat_action, send_file, set_message_reaction
from tai42_channel_telegram.compose import (
    _CAPTION_MAX_UTF16_UNITS,
    _ask_reply_markup,
    _drawn_reply_hint,
    _file_media,
    _flat_options_keyboard,
    _guard_reply_hint,
    _interactive_body,
    _link_lines,
    _location_sends,
    _media_send,
    _question_text,
    _reject_unrenderable_media,
    _sections_keyboard,
    _utf16_units,
)
from tai42_channel_telegram.connections import CONNECTOR_ID, Bot, connection_settings, sending_bot
from tai42_channel_telegram.correlation import (
    keep_ask_anchor,
    release_ask,
    scoped_correlation_key,
    set_options,
    telegram_correlation_store,
)
from tai42_channel_telegram.outbound_media import file_part
from tai42_channel_telegram.settings import require_address_setting, telegram_settings


async def _resolve_send(recipient: str | None, sender_identity: str | None) -> tuple[Bot, str]:
    """The bot a send goes out as and the chat it targets, from one read of the bot's connection."""
    bot = await sending_bot(sender_identity)
    if sender_identity is None:
        return bot, _resolve_target(recipient)
    return bot, recipient if recipient is not None else _default_target()


def _resolve_target(recipient: str | None) -> str:
    """Resolve the target chat id, fail closed against the operator allowlist.

    A caller-supplied ``recipient`` must be on
    ``CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS`` or the send is refused; ``None`` uses
    ``CHANNEL_TELEGRAM_DEFAULT_RECIPIENT`` (must be set). The allowlist gates only
    caller-supplied values. Either refusal is a :class:`ChannelAddressError`.
    """
    settings = telegram_settings()
    if recipient is None:
        return _default_target()
    if recipient not in set(settings.allowed_recipients):
        raise ChannelAddressError(
            f"recipient {recipient!r} is not on CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS; refusing to send"
        )
    return recipient


def _default_target() -> str:
    """``CHANNEL_TELEGRAM_DEFAULT_RECIPIENT``, or raise :class:`ChannelAddressError` naming it when unset."""
    return require_address_setting(telegram_settings().default_recipient, "CHANNEL_TELEGRAM_DEFAULT_RECIPIENT")


def _result_message_id(data: dict[str, Any], context: str) -> int:
    """The integer ``result.message_id`` from an ``ok: true`` send, or raise.

    Every send returns the id the medium minted; its absence on an ``ok`` body is a
    loud :class:`ChannelDeliveryError` (a reply/tap could never be routed back to a
    send with no id).
    """
    result = data.get("result")
    message_id = result.get("message_id") if isinstance(result, dict) else None
    if not isinstance(message_id, int):
        raise ChannelDeliveryError(f"telegram send ok response for {context} carried no result.message_id")
    return message_id


def _result_chat_id(data: dict[str, Any], context: str) -> int:
    """The integer ``result.chat.id`` from an ``ok: true`` send, or raise.

    The AUTHORITATIVE numeric chat id Telegram resolved the delivered message to. The
    correlation and options writers scope their anchors by THIS id, never by the
    configured ``recipient`` string — a recipient may be an ``@username`` (or the numeric
    id), while the inbound reader only ever derives the numeric ``chat.id`` from an update.
    Scoping the write by the same numeric id keeps writer and reader keys aligned so an
    ``@username`` delivery's reply/tap still resolves. Its absence on an ``ok`` body is a
    loud :class:`ChannelDeliveryError` (an anchor keyed on a missing chat could never be
    read back).
    """
    result = data.get("result")
    chat = result.get("chat") if isinstance(result, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    if not isinstance(chat_id, int):
        raise ChannelDeliveryError(f"telegram send ok response for {context} carried no result.chat.id")
    return chat_id


class _Send:
    """One send as one bot: its Bot API calls, the messages they produced in order, and their chat.

    The first response gives the chat (``_result_chat_id``), the numeric id the inbound door passes
    as ``client_address`` for a message from that chat, which an ``@username`` target never is. A
    call that fails once a message is out raises an error naming the delivered ids and never
    retryable: a fresh attempt would send those messages again.
    """

    def __init__(self, bot: Bot) -> None:
        self._bot = bot
        self._message_ids: list[str] = []
        self._chat_id: int | None = None

    async def call(self, method: str, payload: dict[str, Any], *, context: str) -> dict[str, Any]:
        """Send one message and return its response."""
        return await self._recorded(call_method(self._bot.token, method, payload, context=context), context)

    async def upload(
        self, item: MediaItem, method: str, file_field: str, fields: dict[str, Any], *, context: str
    ) -> dict[str, Any]:
        """Send the file ``item`` as one message and return its response."""

        async def _upload() -> dict[str, Any]:
            return await send_file(self._bot.token, method, fields, await file_part(item, file_field), context)

        return await self._recorded(_upload(), context)

    async def _recorded(self, sending: Awaitable[dict[str, Any]], context: str) -> dict[str, Any]:
        try:
            data = await sending
        except ChannelDeliveryError as exc:
            if not self._message_ids:
                raise
            raise ChannelDeliveryError(
                f"telegram multi-part send failed after delivering {self._message_ids}: {exc}"
            ) from exc
        message_id = _result_message_id(data, context)
        if self._chat_id is None:
            self._chat_id = _result_chat_id(data, context)
        self._message_ids.append(str(message_id))
        return data

    def outcome(self) -> SendOutcome:
        """The :class:`SendOutcome` of the recorded messages; raises when the send produced none."""
        if self._chat_id is None:
            raise ChannelDeliveryError("telegram send produced no message")
        return SendOutcome(our_identity=self._bot.id, address=str(self._chat_id), message_ids=list(self._message_ids))


class TelegramChannel:
    """Satisfies the :class:`~tai42_contract.channels.Channel` protocol.

    Stateless — the settings and the bot's connection are read at each send, so a changed
    credential is the next send's.
    """

    # The connector whose connections are the bots a conversation route on this channel names.
    connector_id: ClassVar[str] = CONNECTOR_ID

    # This channel sends file media (photo/document/video/audio) and renders tappable
    # options, sectioned lists, headers and footers as native inline keyboards; the central
    # notify_user / conversations capability guards read these before dispatching a media,
    # location or interactive notification.
    supports_media_notifications: ClassVar[bool] = True
    supports_location_notifications: ClassVar[bool] = True
    supports_interactive_notifications: ClassVar[bool] = True
    # A ``form`` ticket is delivered as a web_app button opening the
    # schema-rendered callback page in an in-chat webview (see ``deliver``).
    supports_form_delivery: ClassVar[bool] = True
    # The webview knows the visitor's zone, so its date and time comes back with the offset.
    supports_form_date_time: ClassVar[bool] = True
    # A reacting form is honored because that server-rendered callback page posts its
    # on-change reaction round-trip to the ticket react door (the ticket in the page's
    # address IS the capability). The ask helper reads this (on top of
    # ``supports_form_delivery``) before admitting a reacting form; the webview opens the
    # same page, which routes the reaction. Absent it, a reacting form to Telegram is
    # refused loudly at the ask door.
    supports_form_reaction: ClassVar[bool] = True
    supports_message_reactions: ClassVar[bool] = True
    # A Bot API chat action lasts about 5 s before Telegram clears it
    # (https://core.telegram.org/bots/api#sendchataction), so the working-on-it
    # refresh loop re-sends the typing action under this lifetime.
    working_signal_expiry_seconds: ClassVar[float] = 5.0
    # Telegram caps a text message at 4096 characters; the conversation-delivery machine splits a
    # long answer against this (an operator may override it per deployment), and ``deliver`` a
    # long question.
    max_message_chars: ClassVar[int] = 4096
    # NOTE: ``supports_template_notifications`` and ``supports_form_notifications`` are
    # deliberately ABSENT (= False): Telegram has no vendor-template concept, and an ask-less
    # form notification has no callback sink for an in-chat webview to POST to. notify_user
    # refuses the matching send up front rather than the channel silently dropping it.

    async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> ChannelAddress:
        """The sending bot's numeric id and the chat a send with these values targets, before sending.

        The bot is the connected one ``sender_identity`` names, else the default connection's. With
        ``sender_identity`` set the recipient is taken verbatim, allowlist
        bypassed, else ``CHANNEL_TELEGRAM_DEFAULT_RECIPIENT``; unset applies the allowlist
        (``_resolve_target``). The address is the target as the caller names it, which may be
        an ``@username``: the numeric chat id is known only from the send's response, which the
        :class:`SendOutcome` reports. An unresolvable target raises :class:`ChannelAddressError`.
        """
        bot, target = await _resolve_send(recipient, sender_identity)
        return ChannelAddress(our_identity=bot.id, address=target)

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        """Deliver an ask ticket over Telegram: the question with its options keyboard, or a form web_app button.

        Returns the :class:`SendOutcome` of every message sent (any file media, then the
        question's), addressed to the numeric chat Telegram resolved the send to.
        """
        bot, target = await _resolve_send(delivery.recipient, delivery.sender_identity)

        # Refuse an unrenderable media item BEFORE any send so a multi-part delivery
        # never lands its media-or-text and then fails on an unsendable one.
        _reject_unrenderable_media(delivery.media)

        # A text ask with no options draws a force_reply whose placeholder is the caller's
        # reply hint; its 1-64 cap is guarded here, before any send, so an over-cap hint
        # lands no media and no message. A text ask WITH options draws the keyboard instead,
        # so its reply hint (if any) is not drawn and not guarded (``_drawn_reply_hint``).
        reply_hint = _drawn_reply_hint(delivery)
        if reply_hint is not None:
            _guard_reply_hint(reply_hint)

        # File media rides ahead of the question as its own message(s) (photo/document/
        # video/audio by kind); link media is appended to the question text (_question_text).
        send = _Send(bot)
        context = f"interaction {delivery.interaction_id}"
        for item in _file_media(delivery.media):
            await send.upload(item, *_media_send(target, item), context=f"{context} media")

        reply_markup, records = _ask_reply_markup(delivery, reply_hint)
        *leading, last = split_message(_question_text(delivery), self.max_message_chars)
        for piece in leading:
            await send.call("sendMessage", {"chat_id": target, "text": piece}, context=context)
        data = await send.call(
            "sendMessage", {"chat_id": target, "text": last, "reply_markup": reply_markup}, context=context
        )

        if delivery.answer_format == "form" or delivery.answer_format in CALLBACK_LINK_FORMATS:
            return send.outcome()

        message_id = _result_message_id(data, context)
        # The chat Telegram actually resolved the send to — the writer scopes its anchor
        # by this numeric id, matching the numeric ``chat.id`` the inbound reader derives.
        chat_id = _result_chat_id(data, context)

        entry = Correlation(
            callback_url=delivery.callback_url,
            interaction_id=delivery.interaction_id,
            ttl_deadline=delivery.timeout_at,
            # The shared answer ladder reads the ask's digression policy off the parked record when
            # a reply lands off-format: it decides retry-and-notify vs bridge.
            on_mismatch=delivery.on_mismatch,
        )
        # The anchor is scoped by the chat it was delivered to: a Telegram message_id is
        # unique only per chat, so the reader (the inbound door) scopes by the incoming
        # update's chat to resolve exactly this ask and never another chat's same-id ask.
        # The response's ``result.chat.id`` is that chat's authoritative numeric id — an
        # ``@username`` recipient never leaks into the key, so the reader's numeric-id key
        # matches. The reservation's lifetime is measured AFTER the send, so the key expires at
        # the deadline; a budget spent mid-send, or an anchor already held, is refused.
        anchor = scoped_correlation_key(bot.id, str(chat_id), str(message_id))
        try:
            await telegram_correlation_store.reserve(anchor, entry)
        except PendingReplyExistsError as exc:
            raise ChannelDeliveryError(
                f"question {delivery.interaction_id} was sent (message_id={message_id}) but its anchor is "
                f"already held by another pending ask; the reply cannot be routed"
            ) from exc
        except Exception as exc:
            raise ChannelDeliveryError(
                f"question {delivery.interaction_id} was sent (message_id={message_id}) but its "
                f"correlation could not be stored; the reply cannot be routed"
            ) from exc

        # Only once the correlation is this question's: a settlement drops the options at the anchor.
        try:
            await keep_ask_anchor(
                delivery.interaction_id, anchor, ttl_seconds=reply_lifetime_seconds(delivery.timeout_at)
            )
        except Exception as exc:
            raise ChannelDeliveryError(
                f"question {delivery.interaction_id} was sent (message_id={message_id}) but its anchor "
                f"could not be stored; it could not be released once it ends"
            ) from exc

        if records:
            # Keep the option records so an inbound callback_query maps its wire token back
            # to the exact option text. A store failure is loud: the keyboard's taps could
            # never be routed (a typed reply would still resolve via the correlation).
            try:
                await set_options(anchor, records, ttl_seconds=reply_lifetime_seconds(delivery.timeout_at))
            except Exception as exc:
                raise ChannelDeliveryError(
                    f"question {delivery.interaction_id} was sent (message_id={message_id}) but its "
                    f"option list could not be stored; button taps cannot be routed"
                ) from exc
        return send.outcome()

    async def settle(self, settlement: ChannelSettlement) -> None:
        """Release what was kept for a question that ended; nothing held is nothing done.

        No connection is read and no message sent is touched. A store fault raises a retryable
        :class:`~tai42_contract.channels.ChannelDeliveryError`.
        """
        await release_ask(settlement.interaction_id)

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        """Send a fire-and-forget message; raise ``ChannelDeliveryError`` on any failure.

        Returns the :class:`SendOutcome`: this bot's id, the numeric chat Telegram resolved the
        send to, and every ``message_id`` Telegram assigned, in send order.

        No reply is expected, so nothing touches the correlation store. The interactive
        surface (flat ``options`` or a sectioned list, with any ``header``/``footer``) is
        sent first, then each file media item (photo/document/video/audio) as its own
        message, then any shared ``location`` (a venue when it carries a name AND an address,
        else the pin, then its one label). A media-only notification (blank message, no interactive surface)
        has no text body: the sendMessage is SKIPPED and only the media/location message(s)
        go out (a ``link`` item still renders as body text, so only a truly text-less send
        omits the message). A tap on a callback button enters the conversation as a visitor
        message, so the option records are kept in a side record (bounded by the bot's
        ``option_tap_ttl_seconds``) for the inbound door to resolve. With
        ``sender_identity`` set the message goes out as the bot it names, to ``recipient``
        verbatim, allowlist bypassed; unset applies the allowlist (``resolve_address``). Exactly
        one send attempt per part.
        """
        bot, target = await _resolve_send(notification.recipient, notification.sender_identity)

        # Refuse an unrenderable media item BEFORE any send (see deliver).
        _reject_unrenderable_media(notification.media)
        if notification.header is not None:
            _reject_unrenderable_media([notification.header])

        send = _Send(bot)
        if notification.options is not None or notification.sections is not None:
            await self._send_interactive(bot, target, notification, send)
        else:
            body = self._plain_body(notification)
            if body.strip():
                await send.call("sendMessage", {"chat_id": target, "text": body}, context="notification")

        for item in _file_media(notification.media):
            await send.upload(item, *_media_send(target, item), context="notification media")

        if notification.location is not None:
            for method, payload in _location_sends(target, notification.location):
                await send.call(method, payload, context="notification location")
        return send.outcome()

    async def signal_working(
        self,
        *,
        recipient: str,
        sender_identity: str | None = None,
        medium_message_id: str | None = None,  # noqa: ARG002 - passed by keyword; a chat's typing action names no message
        active: bool = True,
    ) -> None:
        """Show ``recipient`` a "working on it" typing action; refreshed by the skeleton loop.

        ``active=True`` sends one ``sendChatAction`` typing to the chat; ``active=False`` is a
        documented no-op — the Bot API has no stop call and the action self-expires (~5 s). The
        chat is ``recipient`` (the numeric chat id the conversation record stores); a non-integer
        ``recipient`` is a caller error and lets ``int()`` raise. A send failure raises
        :class:`~tai42_contract.channels.ChannelDeliveryError`, which the loop logs and counts.
        """
        if not active:
            return
        await send_chat_action((await sending_bot(sender_identity)).token, int(recipient), "typing")

    async def react_to_message(self, reaction: MessageReaction) -> None:
        """Put one emoji on the participant's message, as the bot ``reaction.sender_identity`` names.

        The chat and the message are the numeric ids the inbound door handed over; another value is
        a caller error and lets ``int()`` raise. An emoji Telegram refuses raises
        :class:`~tai42_contract.channels.ChannelInputError`, any other failure
        :class:`~tai42_contract.channels.ChannelDeliveryError`.
        """
        bot = await sending_bot(reaction.sender_identity)
        await set_message_reaction(bot.token, int(reaction.recipient), int(reaction.medium_message_id), reaction.emoji)

    @staticmethod
    def _plain_body(notification: ChannelNotification) -> str:
        """The text body of a NON-interactive notification.

        The message with any ``link`` media appended, or just the link lines for a
        media-only send (no leading blank line from an empty message).
        """
        link_lines = _link_lines(notification.media)
        if notification.message.strip():
            return "\n".join([notification.message, *link_lines])
        return "\n".join(link_lines)

    async def _send_interactive(self, bot: Bot, target: str, notification: ChannelNotification, send: _Send) -> None:
        """Send one interactive notification (flat ``options`` or a sectioned list) and store its option side record.

        The keyboard carries the reply/link buttons; the body carries the prompt, any
        section titles, link-media lines and an italic footer. A media ``header`` rides the
        standard composition — the media sent WITH the body as caption and the keyboard
        attached when the body fits Telegram's caption cap, else a separate media message
        followed by the text-plus-keyboard message.
        """
        if notification.options is not None:
            keyboard, records = _flat_options_keyboard(notification.options)
            section_titles: list[str] = []
        else:
            if notification.sections is None:
                raise AssertionError
            keyboard, records = _sections_keyboard(notification.sections)
            section_titles = [section.title for section in notification.sections]

        body_text, parse_mode = _interactive_body(
            notification.message, _link_lines(notification.media), section_titles, notification.footer
        )

        anchor = await self._send_interactive_message(
            send, target, notification.header, body_text, parse_mode, keyboard
        )

        if records:
            # Keep the option records so an inbound callback_query maps its wire token back to
            # the exact option; a tap enters the conversation as a visitor message. A store
            # failure is loud: the keyboard's taps could never be routed.
            message_id = _result_message_id(anchor, "notification")
            chat_id = _result_chat_id(anchor, "notification")
            try:
                await set_options(
                    scoped_correlation_key(bot.id, str(chat_id), str(message_id)),
                    records,
                    ttl_seconds=connection_settings(bot).option_tap_ttl_seconds,
                )
            except Exception as exc:
                raise ChannelDeliveryError(
                    f"notification was sent (message_id={message_id}) but its option list could not be "
                    f"stored; button taps cannot be routed"
                ) from exc

    @staticmethod
    async def _send_interactive_message(
        send: _Send,
        target: str,
        header: MediaItem | None,
        body_text: str,
        parse_mode: str | None,
        keyboard: dict[str, Any],
    ) -> dict[str, Any]:
        """Send the message that CARRIES the inline keyboard and return its response, the anchor's.

        With no header it is one ``sendMessage``. With a media header it rides the standard
        composition: the media sent WITH the body as its caption and the keyboard attached
        (one message) when the body fits Telegram's caption cap; a longer body degrades to a
        separate media message (no caption) followed by the text-plus-keyboard message.
        """
        controls: dict[str, Any] = {"reply_markup": keyboard}
        if parse_mode is not None:
            controls["parse_mode"] = parse_mode
        if header is not None:
            # The caption of a header message is the body, never the item's own.
            method, file_field, fields = _media_send(target, header.model_copy(update={"caption": None}))
            if _utf16_units(body_text) <= _CAPTION_MAX_UTF16_UNITS:
                captioned = {**fields, "caption": body_text, **controls}
                return await send.upload(header, method, file_field, captioned, context="notification header")
            await send.upload(header, method, file_field, fields, context="notification header")
        payload = {"chat_id": target, "text": body_text, **controls}
        return await send.call("sendMessage", payload, context="notification")
