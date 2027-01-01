"""The reply-correlation and conversation-bridge seam of the inbound door.

Both an inbound text message and an inbound media member route the same way: a reply quoting
the message of a pending ask resolves that ask through the ONE shared ladder; every other
message bridges as a fresh turn keyed by the bot's id and the chat id. That routing, the opaque
entry-params it carries, the sender-locale hint, and the ack helper live here so both callers
share one implementation. A person's emoji on a message bridges under the same key, through the
bridge's reaction door, and never reaches the ladder.
"""

from __future__ import annotations

import logging

from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.channels import InboundAnswerOutcome, InboundBridge, MessageReactionIn
from tai42_contract.conversations import ReactionRateLimitedError
from tai42_contract.interactions import MediaItem
from tai42_contract.locale import InvalidLocaleError, normalize_optional_locale
from tai42_kit.conversations.entry_params import OverBoundParamsMode, bound_entry_params, put_entry_param

from tai42_channel_telegram.channel_door import CHANNEL_DOOR_NAME
from tai42_channel_telegram.connections import Bot
from tai42_channel_telegram.correlation import (
    StoredOption,
    scoped_correlation_key,
    telegram_correlation_store,
)
from tai42_channel_telegram.webhook import ignored

logger = logging.getLogger(__name__)

# Inbound entry-params vocabulary — the channel's PUBLIC contract for the opaque
# ``payload["params"]`` a channel-agnostic tool consumer reads. They ride a bridged tap onto
# its turn, and a tap that answers a pending ask beside the claimed answer. The keys:
#
#   reply_id           — the AUTHOR-SET id of the tapped reply option / list row, echoed
#                        back so a consumer sees WHICH option was tapped, not just its label.
#                        Absent when the option carried no author-set id (a plain option, or
#                        a select/suggested-reply ask whose options carry none).
#   reply_description  — a tapped sectioned-row's secondary description line, when it had one.
#
# All values are transport-bounded by the contract through the kit's entry-params policy
# (``tai42_kit.conversations.entry_params``): a value over ``ENTRY_PARAM_VALUE_MAX_CHARS`` is
# dropped (never truncated; logged and counted), and in the rare event the aggregate still
# overflows a bound the whole set is dropped (logged and counted) and the turn bridges without
# it — a participant message is never lost to a params bound.

# The shared ladder's outcome -> this webhook's ``{"data": {"status": ...}}`` ack. The
# statuses are this webhook's stable ack vocabulary: a resolved answer forwards,
# a kept re-answerable ask reads "rejected", and a bridged reply reads "accepted" — the
# same string a fresh-turn bridge returns, covering both a released bridge (gone ask /
# hard mismatch) and a bridge-policy digression that KEPT the ask (BRIDGED_KEPT).
# NO_CORRELATION is absent: the caller bridges that miss and returns the bridge's own ack.
_ACK_STATUS = {
    InboundAnswerOutcome.FORWARDED: "forwarded",
    InboundAnswerOutcome.RETRY_KEPT: "rejected",
    InboundAnswerOutcome.BRIDGED: "accepted",
    InboundAnswerOutcome.BRIDGED_KEPT: "accepted",
}


def _provider_message_id(bot: Bot, update: dict[str, object]) -> str:
    """The update's id on the platform, ``<bot id>:<update_id>``: two bots number their updates alike."""
    return f"{bot.id}:{update['update_id']}"


def _message_medium_id(message: dict[str, object]) -> str | None:
    """The ``message_id`` of a message, or of a reaction's message, as a quote names it; ``None`` for no integer."""
    message_id = message.get("message_id")
    return str(message_id) if isinstance(message_id, int) else None


def _reply_to_message_id(message: dict[str, object]) -> str | None:
    """The ``message_id`` of the message ``message`` replies to, or ``None`` when it replies to none.

    Read from ``reply_to_message.message_id`` (an integer). In a forum topic Telegram fills
    ``reply_to_message`` with the topic's own first message on every message posted to the topic,
    whether or not the sender replied to it: a topic message (``is_topic_message``) whose
    ``reply_to_message`` is the topic's first message (its ``message_id`` equals the message's
    ``message_thread_id``) replies to none. ``external_reply`` (a reply to a message of another
    chat) is not read: its id is scoped to that other chat.
    """
    reply_to = message.get("reply_to_message")
    replied_id = reply_to.get("message_id") if isinstance(reply_to, dict) else None
    if not isinstance(replied_id, int) or isinstance(replied_id, bool):
        return None
    if message.get("is_topic_message") is True and replied_id == message.get("message_thread_id"):
        return None
    return str(replied_id)


def _no_message_id() -> JSONResponse:
    return JSONResponse({"error": "message carries no integer message_id"}, status_code=400)


def _ignored(reason: str) -> JSONResponse:
    logger.info("telegram inbound: update ignored: %s", reason)
    return ignored()


def _reply_params(option: StoredOption) -> dict[str, str] | None:
    """The opaque entry-params a bridged tap carries from the tapped option.

    The author-set ``reply_id`` and a sectioned-row's ``reply_description`` (each bounded, absent
    when the option carried none). ``None`` when the option carries neither — a
    select/suggested-reply ask's minted options, say.
    """
    params: dict[str, str] = {}
    put_entry_param(params, "reply_id", option.id, door=CHANNEL_DOOR_NAME)
    put_entry_param(params, "reply_description", option.description, door=CHANNEL_DOOR_NAME)
    return params or None


def _inbound_locale(update: dict[str, object]) -> str | None:
    """The participant's BCP 47 locale off a Telegram update — the sender's ``language_code``.

    The IETF tag Telegram attaches to every ``from``, read off the message or the callback_query.
    Canonicalized defensively: a malformed value is dropped to ``None`` (never a 5xx that would have
    Telegram redeliver the poison update), so the turn still runs, just without a locale hint.
    """
    sender: object = None
    for key in ("message", "callback_query"):
        node = update.get(key)
        if isinstance(node, dict) and isinstance(node.get("from"), dict):
            sender = node["from"]
            break
    if not isinstance(sender, dict):
        return None
    code = sender.get("language_code")
    if not isinstance(code, str) or not code.strip():
        return None
    try:
        return normalize_optional_locale(code)
    except InvalidLocaleError:
        logger.warning("telegram inbound: dropping malformed language_code %r", code)
        return None


async def _resolve_answer(
    bot: Bot,
    replied_id: int,
    chat_id: int,
    text: str,
    update: dict[str, object],
    *,
    medium_message_id: str | None,
    reply_to_medium_message_id: str | None,
    params: dict[str, str] | None = None,
) -> Response | None:
    """Resolve a reply or a tap against its pending ask via the ONE shared ladder.

    The correlation key is the anchor message scoped by the bot and its chat (a Telegram
    ``message_id`` is unique only per chat, and one person's chats with two bots share the
    chat id); the answer is the reply text verbatim. The ladder claims the answer in-process
    and acts on how the claim ended (release / keep-and-notify / bridge) over the plugin's
    :class:`CorrelationStore` — the plugin keeps only its transport ack. Returns the webhook
    ack for a resolved/kept/bridged outcome, or ``None`` on a correlation miss so the caller
    bridges the reply as a fresh turn (the ladder never bridges on a miss; the caller does). An
    :class:`AnswerForwardError` (the question's own submit check failed) or a store fault
    propagates to a 500 so Telegram redelivers and re-runs the ladder.

    ``medium_message_id`` is the end user's own ``message_id`` a quote names, ``None``
    for a button tap (no message of theirs). ``reply_to_medium_message_id`` is the
    ``message_id`` of the message the reply quotes (for a button tap, the message holding
    the keyboard), ``None`` when it quotes none; the bridge carries it on both arms.
    """
    result = await tai42_app.channels.handle_inbound_answer(
        channel_id="telegram",
        correlation_key=scoped_correlation_key(bot.id, str(chat_id), str(replied_id)),
        answer=text,
        store=telegram_correlation_store,
        bridge=InboundBridge(
            channel_id="telegram",
            our_identity=bot.id,
            client_address=str(chat_id),
            # The provider attests the chat id, so it is both the conversation identity
            # and the party the turn cap holds accountable.
            cap_key=str(chat_id),
            provider_message_id=_provider_message_id(bot, update),
            medium_message_id=medium_message_id,
            reply_to_medium_message_id=reply_to_medium_message_id,
            bridge_text=text,
            # Opaque enrichment; the ladder hands it to the claim and onto a bridged turn.
            params=bound_entry_params(params, mode=OverBoundParamsMode.DROP, door=CHANNEL_DOOR_NAME),
            locale=_inbound_locale(update),
        ),
    )
    if result.outcome is InboundAnswerOutcome.NO_CORRELATION:
        return None
    return JSONResponse({"data": {"status": _ACK_STATUS[result.outcome]}}, status_code=200)


async def _bridge(
    bot: Bot,
    chat_id: int,
    text: str,
    update: dict[str, object],
    *,
    medium_message_id: str | None,
    reply_to_medium_message_id: str | None,
    params: dict[str, str] | None = None,
    attachments: list[MediaItem] | None = None,
) -> Response:
    """Hand an uncorrelated user message to the conversation bridge.

    ``client_address`` is the numeric chat id; ``medium_message_id`` is the end user's own
    ``message_id`` a quote names, ``None`` for a button tap; ``reply_to_medium_message_id`` is the ``message_id``
    the message quotes (the keyboard's message for a tap), ``None`` when it quotes none.
    ``params`` are the channel's opaque tap enrichment (reply_id /
    reply_description — see the module's vocabulary block) plus the parity ``media_*``
    vocabulary of a media turn, validated against the contract's transport bounds and
    dropped whole on a violation so a poison value never 5xx-loops. ``attachments`` is the
    typed served media the participant sent, ingested through the platform seam. ``text`` is
    non-blank: every caller has read it from the update first. No route bound -> ack + log; a
    transient failure propagates (500).
    """
    try:
        await tai42_app.conversations.accept(
            channel="telegram",
            our_identity=bot.id,
            client_address=str(chat_id),
            # The provider attests the chat id, so it is both the conversation identity
            # and the party the turn cap holds accountable.
            cap_key=str(chat_id),
            text=text,
            provider_message_id=_provider_message_id(bot, update),
            medium_message_id=medium_message_id,
            reply_to_medium_message_id=reply_to_medium_message_id,
            # Telegram redelivers a 5xx forever: an over-bound set is dropped (logged and
            # counted), never the participant's message.
            params=bound_entry_params(params, mode=OverBoundParamsMode.DROP, door=CHANNEL_DOOR_NAME),
            attachments=attachments,
            locale=_inbound_locale(update),
        )
    except LookupError:
        # No route bound for this identity — ack so Telegram stops redelivering a
        # permanently-unrouted address. A transient failure instead propagates
        # (-> 500) so Telegram redelivers rather than dropping the message.
        logger.warning("telegram inbound: no conversation route for chat_id=%s; ignoring", chat_id)
        return _ignored("no conversation route for this message")
    return JSONResponse({"data": {"status": "accepted"}}, status_code=200)


async def _bridge_reactions(bot: Bot, chat_id: int, reactions: list[MessageReactionIn]) -> Response:
    """Hand the reactions of one update to the conversation bridge, each on its own.

    One over the route's rate cap is logged and lost, and the others still go in. No route
    bound, or no thread of the chat -> ack + log; any other failure propagates (500), and Telegram's
    repeat hands every reaction over again under the same ``event_id``.
    """
    for reaction in reactions:
        try:
            await tai42_app.conversations.accept_reaction(
                channel="telegram",
                our_identity=bot.id,
                client_address=str(chat_id),
                # The provider attests the chat id, so it is both the conversation identity
                # and the party the reaction cap holds accountable.
                cap_key=str(chat_id),
                reaction=reaction,
            )
        except LookupError:
            logger.warning(
                "telegram inbound: no conversation route or thread for the reaction of chat_id=%s; ignoring", chat_id
            )
            return _ignored("no conversation route or thread for this reaction")
        except ReactionRateLimitedError as exc:
            logger.warning(
                "telegram inbound: reaction %s of chat_id=%s is over the rate cap and is lost: %s",
                reaction.event_id,
                chat_id,
                exc,
            )
    return JSONResponse({"data": {"status": "accepted"}}, status_code=200)


async def _resolve_or_bridge(
    bot: Bot,
    chat_id: int,
    text: str,
    message: dict[str, object],
    update: dict[str, object],
    params: dict[str, str] | None = None,
    attachments: list[MediaItem] | None = None,
    *,
    reply_to_medium_message_id: str | None,
) -> Response:
    """Resolve a reply against a pending ask, or bridge the message as a fresh turn.

    The ONE reply-correlation shared by the text and media paths: a ForceReply reply is recognised
    by ``reply_to_message.message_id`` (the pending ask's anchor, scoped by the bot and its chat).
    While the anchor is pending, the shared ladder resolves the ask with ``text`` + ``params``; a
    correlation miss (over/never-ours) or a non-reply falls through to the bridge.

    The ask's answer is text + ``params`` by contract: the answer ladder carries no typed
    attachments, so a correlated media reply resolves the ask with the caption/placeholder text and
    the parity ``media_*`` params only, while ``attachments`` (the typed served media) rides the
    bridge fallthrough alone.

    ``reply_to_medium_message_id`` is the ``message_id`` the message quotes
    (:func:`_reply_to_message_id`), handed to both arms.
    """
    medium_message_id = _message_medium_id(message)
    if medium_message_id is None:
        return _no_message_id()
    reply_to = message.get("reply_to_message")
    replied_id = reply_to.get("message_id") if isinstance(reply_to, dict) else None
    if isinstance(replied_id, int):
        resolved = await _resolve_answer(
            bot,
            replied_id,
            chat_id,
            text,
            update,
            medium_message_id=medium_message_id,
            reply_to_medium_message_id=reply_to_medium_message_id,
            params=params,
        )
        if resolved is not None:
            return resolved
    return await _bridge(
        bot,
        chat_id,
        text,
        update,
        medium_message_id=medium_message_id,
        reply_to_medium_message_id=reply_to_medium_message_id,
        params=params,
        attachments=attachments,
    )
