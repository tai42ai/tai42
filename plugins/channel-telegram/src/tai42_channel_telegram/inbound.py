"""The public inbound route Telegram's webhook POSTs a bot's updates to.

``POST /api/channels/telegram/inbound/{bot_id}`` (declared ``public: true`` in
``tai-plugin.yml``): an update names no bot, so the path does. The door checks the webhook
secret, reads the bounded body, finds the connection of the path's bot, claims the update,
then routes it. An update of a bot no connection serves is logged and acked, so Telegram
does not repeat it.

A reply quoting a pending question's message, or a tap on its keyboard, answers the question
from whatever chat it was sent to; a media reply answers with the caption/placeholder text and
the parity ``media_*`` params (the answer ladder carries no typed attachment). Every other user
message — a fresh text or media member (photo/document/audio/voice/video/video_note/animation/
sticker), and a reply whose question is over — is a bridge message handed to the conversation
bridge keyed by the bot's id and the chat id. A text that is blank gets the one unreadable
notice; any other content a user sends that this channel has no reader for (a labelled member
such as poll/dice/venue/contact/location/game, or a member it does not name) gets the one
generic unsupported notice instead of a silent drop. A service message (a chat event, not the
user's message) is acked and ignored. A change of someone's emoji on a message is handed to the
conversation bridge's reaction door, one reaction per emoji put or taken off, and answers no
question.

Telegram redelivers until a 2xx, so each branch picks its status deliberately:
verification failures deny (401/500), an unrouted or out-of-scope update acks
(200, logged), and a transient failure raises (500) so redelivery is the recovery.
Each update is claimed on its bot and ``update_id`` before any work: an update already handled
is acked, one another delivery is handling now answers 503 so Telegram repeats it after
that delivery, and an update answered with anything but a 2xx is released for the repeat.
"""

from __future__ import annotations

import logging
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelDeliveryError, MessageReactionIn
from tai42_contract.conversations import InboundRejectionReason
from tai42_kit.conversations.inbound_claim import DeliveryInFlightError

from tai42_channel_telegram.channel_door import CHANNEL_DOOR_NAME, CHANNEL_NAME
from tai42_channel_telegram.client import answer_callback_query
from tai42_channel_telegram.connections import Bot, served_bot
from tai42_channel_telegram.correlation import claim_delivery, get_options, scoped_correlation_key, settle_delivery
from tai42_channel_telegram.inbound_bridge import (
    _bridge,
    _bridge_reactions,
    _ignored,
    _inbound_locale,
    _message_medium_id,
    _no_message_id,
    _reply_params,
    _reply_to_message_id,
    _resolve_answer,
    _resolve_or_bridge,
)
from tai42_channel_telegram.inbound_media import _bridge_media, _MediaMessage, _resolve_media
from tai42_channel_telegram.webhook import read_update, verify_webhook_secret

tai42_app.channels.declare_door(CHANNEL_NAME, __name__)

logger = logging.getLogger(__name__)


class StatusAck(BaseModel):
    """The webhook's ack status naming which branch handled the update."""

    status: Literal["accepted", "forwarded", "ignored", "rejected"]


class _UpdateNotHandledError(Exception):
    """The update was answered with a non-2xx response, so its claim is released for Telegram's repeat."""

    def __init__(self, response: Response) -> None:
        super().__init__(response.status_code)
        self.response = response


def _tapped_label(message: dict[str, object], data: str) -> str | None:
    """The label of the button carrying ``data`` in ``message``'s inline keyboard, or ``None``.

    Read from ``reply_markup.inline_keyboard`` (rows of buttons with ``text`` and
    ``callback_data``). ``None`` when the message carries no keyboard, no button carries the
    token, or that button's label is blank.
    """
    markup = message.get("reply_markup")
    rows = markup.get("inline_keyboard") if isinstance(markup, dict) else None
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, list):
            continue
        for button in row:
            if isinstance(button, dict) and button.get("callback_data") == data:
                text = button.get("text")
                return text if isinstance(text, str) and text.strip() else None
    return None


async def _bridge_stale_tap(
    bot: Bot,
    chat_id: int,
    message: dict[str, object],
    data: str,
    update: dict[str, object],
    tapped_message_id: str,
) -> Response:
    """Bridge a tap whose token no live option holds as the user's message carrying the tapped label.

    The tap answers nothing, so it never reaches the answer ladder and never claims or changes a
    live ask. Its label is read off the query's own keyboard and bridged as a reply to the
    keyboard's message, with no params (no option record, no author-set id or description). A
    query that carries no such label gets the one choice-unavailable notice.
    """
    label = _tapped_label(message, data)
    if label is None:
        return await _notify_rejected(bot, chat_id, update, "callback_query", InboundRejectionReason.CHOICE_UNAVAILABLE)
    return await _bridge(
        bot,
        chat_id,
        label,
        update,
        medium_message_id=None,
        reply_to_medium_message_id=tapped_message_id,
    )


async def _notify_rejected(
    bot: Bot, chat_id: int, update: dict[str, object], kind: str, reason: InboundRejectionReason
) -> Response:
    """Send the user the one notice for an inbound content that cannot become a turn, then ack.

    Routes through the shared ``notify_inbound_rejected`` chokepoint (the single participant
    notice + operator event) rather than silently dropping the update, then acks so Telegram
    stops redelivering it.
    """
    await tai42_app.conversations.notify_inbound_rejected(
        channel_id="telegram",
        recipient=str(chat_id),
        sender_identity=bot.id,
        kind=kind,
        reason=reason,
        locale=_inbound_locale(update),
    )
    return _ignored(f"inbound {kind} rejected: {reason}")


async def _resolve_callback(bot: Bot, update: dict[str, object]) -> Response:
    """Resolve an inline-keyboard button tap (a ``callback_query`` update).

    The tapped button's ``callback_data`` is the option's wire token; the anchor ``message_id``
    the query reports keys the side record holding that message's option records, so the token
    maps back to the exact :class:`StoredOption` — its text (submitted as the turn) and its
    author-set id / description (carried as ``params.reply_id`` / ``params.reply_description``).
    A select / suggested-reply tap resolves through the shared ladder (like a typed reply); a
    notify-option tap (no pending ask — a correlation miss) enters the conversation as a visitor
    message via the bridge. A tap whose token no live option record holds (an expired ask, a
    stale keyboard) answers nothing and claims no ask: the tapped button's label, read off the
    query's own keyboard, bridges as the user's message with no params; when the query carries
    no such label (an inaccessible message has no keyboard) the user gets the one
    choice-unavailable notice.

    The callback query is answered first (best-effort) so the button's spinner clears
    regardless of the routing outcome; a failure there is logged, never raised (an
    unanswered callback must not 5xx the webhook and force a redelivery).
    """
    callback_query = update.get("callback_query")
    if not isinstance(callback_query, dict):  # defensive — the caller checked this
        return _ignored("update carries no callback_query")

    query_id = callback_query.get("id")
    if isinstance(query_id, str) and query_id:
        try:
            await answer_callback_query(bot.token, query_id)
        except ChannelDeliveryError as exc:
            logger.warning("telegram inbound: answerCallbackQuery for %s failed: %s", query_id, exc)

    message = callback_query.get("message")
    if not isinstance(message, dict):
        return _ignored("callback query carries no anchor message/chat id")
    chat = message.get("chat")
    message_id = message.get("message_id")
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    data = callback_query.get("data")
    if not isinstance(message_id, int) or not isinstance(chat_id, int):
        return _ignored("callback query carries no anchor message/chat id")
    if not isinstance(data, str) or not data:
        return _ignored("callback query carries no callback_data token")

    # A tap is a reply to the message holding the keyboard, in the tapping chat.
    tapped_message_id = str(message_id)
    options = await get_options(scoped_correlation_key(bot.id, str(chat_id), tapped_message_id))
    matched = None if options is None else next((option for option in options if option.callback_data == data), None)
    if matched is None:
        return await _bridge_stale_tap(bot, chat_id, message, data, update, tapped_message_id)
    text = matched.text
    # Opaque tap enrichment: the author-set id and any row description.
    reply_params = _reply_params(matched)

    # A tap on a pending ask resolves via the ladder; a miss (a notify option, or an ask
    # that is over) falls through to the bridge, as the typed reply does.
    resolved = await _resolve_answer(
        bot,
        message_id,
        chat_id,
        text,
        update,
        medium_message_id=None,
        reply_to_medium_message_id=tapped_message_id,
        params=reply_params,
    )
    if resolved is not None:
        return resolved
    return await _bridge(
        bot,
        chat_id,
        text,
        update,
        medium_message_id=None,
        reply_to_medium_message_id=tapped_message_id,
        params=reply_params,
    )


def _reaction_name_and_emoji(reaction_type: dict[str, Any]) -> tuple[str, str | None]:
    """What names a Bot API ``ReactionType`` in an event id, and its emoji; a paid reaction has no emoji."""
    match reaction_type["type"]:
        case "emoji":
            return reaction_type["emoji"], reaction_type["emoji"]
        case "custom_emoji":
            return reaction_type["custom_emoji_id"], reaction_type["custom_emoji_id"]
        case "paid":
            return "paid", None
        case unknown:
            raise ValueError(f"telegram reaction of an unknown type {unknown!r}")


async def _route_reaction(bot: Bot, update_id: object, reaction: dict[str, Any]) -> Response:
    """Hand over every emoji a ``message_reaction`` update changed, those taken off first.

    ``old_reaction`` and ``new_reaction`` are the person's whole lists before and after the change,
    so the emoji of one alone are the changed ones. The person is the ``user``, or the
    ``actor_chat`` an anonymous one reacts as.
    """
    chat = reaction.get("chat")
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    if not isinstance(chat_id, int):
        return _ignored("message reaction carries no chat id")
    medium_message_id = _message_medium_id(reaction)
    if medium_message_id is None:
        return _no_message_id()
    old = dict(map(_reaction_name_and_emoji, reaction["old_reaction"]))
    new = dict(map(_reaction_name_and_emoji, reaction["new_reaction"]))
    taken_off = [(name, emoji, True) for name, emoji in old.items() if name not in new]
    put_on = [(name, emoji, False) for name, emoji in new.items() if name not in old]
    actor = reaction.get("user") or reaction.get("actor_chat")
    return await _bridge_reactions(
        bot,
        chat_id,
        [
            MessageReactionIn(
                event_id=f"{update_id}:{name}:{'removed' if removed else 'added'}",
                emoji=emoji,
                removed=removed,
                participant=str(actor["id"]) if actor else None,
                medium_message_id=medium_message_id,
            )
            for name, emoji, removed in taken_off + put_on
        ],
    )


class _Bridgeable(NamedTuple):
    """A text message that becomes a turn: its numeric chat id and the turn text."""

    chat_id: int
    text: str


class _Refused(NamedTuple):
    """A message this channel refuses with one notice: its chat id, the content kind, and the reason."""

    chat_id: int
    kind: str
    reason: InboundRejectionReason


# The Bot API ``Message`` content members a user can send or forward that this channel recognises
# but has no reader for, each mapped to the neutral content label the rejection names.
_CONTENT_LABELS: dict[str, str] = {
    "poll": "poll",
    "dice": "dice",
    "venue": "venue",
    "contact": "contact",
    "location": "location",
    "game": "game",
    "story": "story",
    "paid_media": "paid_media",
    "checklist": "checklist",
    "giveaway": "giveaway",
    "giveaway_winners": "giveaway_winners",
    "rich_message": "rich_message",
}

# The Bot API ``Message`` members this channel treats as a chat event, not the user's message:
# service-message members of the Bot API, plus the chat-state members (membership, title, photo,
# migration, pin, login). A message carrying one is acked and ignored; a service member not
# listed here falls to the ``other`` default.
_SERVICE_MEMBERS: frozenset[str] = frozenset(
    {
        "new_chat_members",
        "left_chat_member",
        "chat_owner_left",
        "chat_owner_changed",
        "new_chat_title",
        "new_chat_photo",
        "delete_chat_photo",
        "group_chat_created",
        "supergroup_chat_created",
        "channel_chat_created",
        "message_auto_delete_timer_changed",
        "migrate_to_chat_id",
        "migrate_from_chat_id",
        "pinned_message",
        "users_shared",
        "chat_shared",
        "gift",
        "unique_gift",
        "gift_upgrade_sent",
        "connected_website",
        "write_access_allowed",
        "proximity_alert_triggered",
        "boost_added",
        "chat_background_set",
        "checklist_tasks_done",
        "checklist_tasks_added",
        "community_chat_added",
        "community_chat_joined",
        "community_chat_removed",
        "direct_message_price_changed",
        "forum_topic_created",
        "forum_topic_edited",
        "forum_topic_closed",
        "forum_topic_reopened",
        "general_forum_topic_hidden",
        "general_forum_topic_unhidden",
        "giveaway_created",
        "giveaway_completed",
        "managed_bot_created",
        "paid_message_price_changed",
        "paid_messages_waived",
        "poll_option_added",
        "poll_option_deleted",
        "suggested_post_approved",
        "suggested_post_approval_failed",
        "suggested_post_declined",
        "suggested_post_paid",
        "ton_wallet_transfer",
        "video_chat_scheduled",
        "video_chat_started",
        "video_chat_ended",
        "video_chat_participants_invited",
        "web_app_data",
    }
)


def _message_fields(message: dict[str, object]) -> _Bridgeable | _MediaMessage | _Refused | Response:
    """Read a message into a text turn, a media message, a refusal, or an ack.

    A non-blank text bridges its ``text``; a blank one is refused as unreadable (kind ``text``).
    A media message (photo/document/audio/voice/video/video_note/animation/sticker) returns
    :class:`_MediaMessage` so the door fetches the bytes, ingests them into served media, and
    bridges ONE turn with the typed attachment. A member of ``_CONTENT_LABELS`` is refused as
    unsupported under its label; a member of ``_SERVICE_MEMBERS`` is acked and ignored. Any
    other message — a content member this channel does not name, or no content member at all,
    which is how the Bot API delivers a content type it does not model — is refused as
    unsupported (kind ``other``) with a WARNING naming the members it carried. A message with no
    chat or no numeric chat id is acked and ignored.
    """
    chat = message.get("chat")
    if not isinstance(chat, dict):
        return _ignored("message carries no chat id")
    chat_id = chat.get("id")
    if not isinstance(chat_id, int):
        return _ignored("message carries no chat id")
    text = message.get("text")
    if isinstance(text, str):
        if not text.strip():
            return _Refused(chat_id, "text", InboundRejectionReason.UNREADABLE)
        return _Bridgeable(chat_id, text)
    member = _resolve_media(message)
    if member is not None:
        raw_caption = message.get("caption")
        caption = raw_caption.strip() if isinstance(raw_caption, str) and raw_caption.strip() else None
        return _MediaMessage(
            chat_id=chat_id,
            member=member,
            caption=caption,
            reply_to_medium_message_id=_reply_to_message_id(message),
        )
    for member_name, kind in _CONTENT_LABELS.items():
        if member_name in message:
            return _Refused(chat_id, kind, InboundRejectionReason.UNSUPPORTED_TYPE)
    if not _SERVICE_MEMBERS.isdisjoint(message):
        return _ignored("service message")
    logger.warning(
        "telegram inbound for chat_id=%s carries no content this channel reads (members: %s); "
        "sending the unsupported notice",
        chat_id,
        sorted(message),
    )
    return _Refused(chat_id, "other", InboundRejectionReason.UNSUPPORTED_TYPE)


@tai42_app.http.custom_route(
    "/inbound/{bot_id}",
    door=CHANNEL_DOOR_NAME,
    methods=["POST"],
    summary="Telegram channel inbound webhook",
    tags=["channels"],
    response_model=StatusAck,
)
async def inbound(request: Request) -> Response:
    """Receive a Telegram webhook update, resolve a pending ask or bridge the message or the reaction.

    A reply to a pending question, or a tap on its keyboard, is claimed as its answer; any
    other message, and an emoji put on or taken off a message, is bridged to the conversation route.
    """
    denied = verify_webhook_secret(request)
    if denied is not None:
        return denied
    update = await read_update(request)
    if isinstance(update, JSONResponse):
        return update

    bot_id = request.path_params["bot_id"]
    bot = await served_bot(bot_id)
    if bot is None:
        return _ignored(f"no connection serves the bot {bot_id}")

    update_id = update.get("update_id")
    if not isinstance(update_id, int):
        return JSONResponse({"error": "update carries no integer update_id"}, status_code=400)

    try:
        claim = await claim_delivery(bot.id, str(update_id))
    except DeliveryInFlightError:
        logger.info(
            "telegram inbound: update %s of bot %s is being handled by another delivery; answered 503",
            update_id,
            bot.id,
        )
        return JSONResponse({"error": "update in flight"}, status_code=503)
    if claim is None:
        return _ignored(f"update {update_id} already handled")
    try:
        async with settle_delivery(claim):
            return await _route_handled_update(bot, update)
    except _UpdateNotHandledError as unhandled:
        return unhandled.response


async def _route_handled_update(bot: Bot, update: dict[str, object]) -> Response:
    """Route one claimed update, raising :class:`_UpdateNotHandledError` for an answer that is not a 2xx."""
    response = await _route_update(bot, update)
    if not 200 <= response.status_code < 300:
        raise _UpdateNotHandledError(response)
    return response


async def _route_update(bot: Bot, update: dict[str, object]) -> Response:
    """Route one claimed update: a button tap, a reaction, a refused content, a media message or a text message."""
    # An inline-keyboard button tap arrives as a callback_query, not a message: it
    # maps the tapped option's index back to its text and resolves/bridges it.
    if isinstance(update.get("callback_query"), dict):
        return await _resolve_callback(bot, update)

    reaction = update.get("message_reaction")
    if isinstance(reaction, dict):
        return await _route_reaction(bot, update["update_id"], reaction)

    message = update.get("message")
    if not isinstance(message, dict):
        return _ignored("update carries no message")
    fields = _message_fields(message)
    if isinstance(fields, Response):
        return fields
    if isinstance(fields, _Refused):
        return await _notify_rejected(bot, fields.chat_id, update, fields.kind, fields.reason)

    # A media message is fetched and ingested into served media FIRST, then routed by the same
    # reply-correlation the text path uses: a reply to a still-pending ask resolves it (text +
    # parity params), otherwise the typed attachment turn bridges.
    if isinstance(fields, _MediaMessage):
        return await _bridge_media(bot, fields, message, update)

    return await _resolve_or_bridge(
        bot,
        fields.chat_id,
        fields.text,
        message,
        update,
        reply_to_medium_message_id=_reply_to_message_id(message),
    )
