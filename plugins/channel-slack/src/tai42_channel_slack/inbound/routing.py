"""The routing of both inbound doors into the conversation.

The correlated-answer ladder (a threaded reply or option tap resolved against its
pending ask) and the conversation bridge (any uncorrelated human message entering
as a fresh turn), the hand-over of a person's emoji on a message, plus the notice
for content a door cannot pass on.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.channels import InboundAnswerOutcome, InboundBridge, MessageReactionIn
from tai42_contract.conversations import InboundRejectionReason, ReactionRateLimitedError
from tai42_kit.conversations.entry_params import OverBoundParamsMode, bound_entry_params

from tai42_channel_slack.channel_door import CHANNEL_DOOR_NAME
from tai42_channel_slack.connection import SlackBot
from tai42_channel_slack.correlation import claim_delivery, settle_delivery, slack_thread_correlation_store

if TYPE_CHECKING:
    from tai42_contract.interactions.models import MediaItem

logger = logging.getLogger(__name__)

# The shared ladder's outcome -> the Events door's JSON ack status. Every non-miss
# outcome is a 2xx Slack accepts; the string is informational (Slack only needs the
# 2xx). A NO_CORRELATION miss is handled by the caller (it bridges).
_EVENTS_ACK = {
    InboundAnswerOutcome.FORWARDED: "forwarded",
    InboundAnswerOutcome.RETRY_KEPT: "rejected",
    InboundAnswerOutcome.BRIDGED: "bridged",
    InboundAnswerOutcome.BRIDGED_KEPT: "bridged",
}


async def refuse_content(
    bot: SlackBot, channel: str, delivery_id: str, *, kind: str, reason: InboundRejectionReason
) -> None:
    """Tell the conversation, once, that a message's content cannot become a turn.

    ``delivery_id`` names the refused part of the event, claimed on its own: a redelivery that another part
    of the message drives never repeats the notice. A fault of the notice step frees the claim and raises,
    so Slack's retry runs it again; a failed send of the notice itself is logged by that step.
    """
    claim = await claim_delivery(delivery_id)
    if claim is None:
        return
    async with settle_delivery(claim):
        await tai42_app.conversations.notify_inbound_rejected(
            channel_id="slack",
            recipient=channel,
            sender_identity=bot.workspace_id,
            kind=kind,
            reason=reason,
        )


async def bridge_message(
    bot: SlackBot,
    channel: str,
    text: str,
    event_id: str,
    *,
    medium_message_id: str | None,
    reply_to_medium_message_id: str | None,
    params: dict[str, str] | None = None,
    provider_message_id: str | None = None,
    attachments: list[MediaItem] | None = None,
) -> Response:
    """Hand one uncorrelated human message to the conversation bridge.

    The conversation's route is the one of ``bot``'s workspace. ``text`` is the message's words: the message
    door refuses a blank message before it routes, while the option-tap door passes the tapped
    option's value, refusing only an empty one. ``params`` is the
    optional opaque channel enrichment the turn carries (e.g. ``reply_id`` from a tapped
    reply option, or the ``media_*`` vocabulary a file share bridges); ``None`` for a
    plain message. ``attachments`` is the typed served :class:`MediaItem` list a file
    share ingested, delivered alongside the parity ``media_*`` params; ``None`` for a
    text-only turn. ``provider_message_id`` overrides the intake dedupe id (a file share
    passes a per-file id so each file of one message dedupes distinctly); it defaults to
    ``event_id``. ``medium_message_id`` is the message ``ts``, the id a later quote of the
    message names (every file of one share carries the same one); ``None`` for a tap, which
    is no message of the participant's own. ``reply_to_medium_message_id`` is the ``ts`` of
    the message this one quotes (a thread reply's parent, a tap's message with the buttons),
    ``None`` when it quotes none. No route bound acks with a debug log; an
    infrastructure failure propagates so Slack redelivers.
    """
    # Slack redelivers a 5xx, so an over-bound params set is dropped (logged and counted) and the
    # participant's message still bridges.
    params = bound_entry_params(params, mode=OverBoundParamsMode.DROP, door=CHANNEL_DOOR_NAME)
    try:
        await tai42_app.conversations.accept(
            channel="slack",
            our_identity=bot.workspace_id,
            client_address=channel,
            # The provider attests the channel id, so it is both the conversation identity
            # and the party the turn cap holds accountable.
            cap_key=channel,
            text=text,
            provider_message_id=provider_message_id if provider_message_id is not None else event_id,
            medium_message_id=medium_message_id,
            reply_to_medium_message_id=reply_to_medium_message_id,
            params=params,
            attachments=attachments,
        )
    except LookupError:
        logger.debug("slack inbound: no conversation route for channel=%s; acking", channel)
        return JSONResponse({"status": "ignored"})
    return JSONResponse({"status": "accepted"})


async def bridge_reaction(bot: SlackBot, channel: str, reaction: MessageReactionIn) -> Response:
    """Hand one person's emoji on a message of ``channel``, or its removal, to the conversation's reaction door.

    The conversation's route is the one of ``bot``'s workspace. No route bound, or no thread standing on it, acks
    with a debug log; a reaction over the hourly cap acks with a warning, and is lost. Any other failure propagates
    so Slack redelivers.
    """
    try:
        await tai42_app.conversations.accept_reaction(
            channel="slack",
            our_identity=bot.workspace_id,
            client_address=channel,
            # The provider attests the channel id, so it is both the conversation identity
            # and the party the reaction cap holds accountable.
            cap_key=channel,
            reaction=reaction,
        )
    except LookupError:
        logger.debug("slack inbound: no conversation route or thread for a reaction in channel=%s; acking", channel)
        return JSONResponse({"status": "ignored"})
    except ReactionRateLimitedError as exc:
        logger.warning("slack inbound: reaction event %s dropped: %s", reaction.event_id, exc)
        return JSONResponse({"status": "ignored"})
    return JSONResponse({"status": "accepted"})


async def resolve_answer(
    bot: SlackBot,
    key: str,
    text: str,
    channel: str,
    event_id: str,
    *,
    medium_message_id: str | None,
    reply_to_medium_message_id: str | None,
    params: dict[str, str] | None = None,
) -> Response:
    """Resolve a correlated threaded reply against its pending ask via the ONE shared ladder, or bridge on a miss.

    ``key`` is the thread's :func:`~tai42_channel_slack.correlation.thread_key`. ``text`` is the
    reply's words: the message door refuses a blank message before it routes, while the
    option-tap door passes the tapped option's value, refusing only an empty one.
    The ask is peeked first (channel-side): a thread reply with no pending ask bridges. A live
    ask hands the text to the ladder (a threaded reply is re-answerable in place, so the
    ladder owns the retry notice, ``owns_retry_notice=False``). ``event_id`` is the
    bridge's dedupe key at the conversation seam and ``medium_message_id`` the reply's
    quotable id, as ``bridge_message`` takes them; ``reply_to_medium_message_id`` is the ``ts`` the
    reply quotes, carried on every arm. An ``AnswerForwardError`` (the question's submit check
    raised or missed its deadline) propagates so the outer guard frees the dedupe claim and Slack's
    retry re-runs the ladder.
    """
    entry = await slack_thread_correlation_store.get_correlation(key)
    if entry is None:
        # No pending ask on this thread (expired / never ours) — bridge like any message.
        return await bridge_message(
            bot,
            channel,
            text,
            event_id,
            medium_message_id=medium_message_id,
            reply_to_medium_message_id=reply_to_medium_message_id,
            params=params,
        )
    # A threaded reply is re-answered in place, so the ladder owns the retry notice and
    # the door reason it carries back is ignored here.
    result = await tai42_app.channels.handle_inbound_answer(
        channel_id="slack",
        correlation_key=key,
        answer=text,
        store=slack_thread_correlation_store,
        bridge=InboundBridge(
            channel_id="slack",
            our_identity=bot.workspace_id,
            client_address=channel,
            # The provider attests the channel id, so it is both the conversation
            # identity and the party the turn cap holds accountable.
            cap_key=channel,
            provider_message_id=event_id,
            medium_message_id=medium_message_id,
            reply_to_medium_message_id=reply_to_medium_message_id,
            bridge_text=text,
            owns_retry_notice=False,
            # Opaque enrichment (e.g. ``reply_id`` from a tapped reply option) the ladder
            # threads to the ask callback and, when the reply is bridged instead, onto the
            # turn — so a tap's author-set id is never dropped on either arm.
            params=params,
        ),
    )
    if result.outcome is InboundAnswerOutcome.NO_CORRELATION:
        return await bridge_message(
            bot,
            channel,
            text,
            event_id,
            medium_message_id=medium_message_id,
            reply_to_medium_message_id=reply_to_medium_message_id,
            params=params,
        )
    return JSONResponse({"status": _EVENTS_ACK[result.outcome]})
