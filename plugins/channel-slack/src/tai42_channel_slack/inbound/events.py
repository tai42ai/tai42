"""The Slack Events API door — ``POST /inbound``.

Public (Slack cannot present the deployment api key) and signature-authenticated
over the exact raw body. Steps:

1. Read a BOUNDED, verified body (413 past the cap, 500 on a missing secret, 401
   on a signature defect) before any event work.
2. ``url_verification`` -> echo the challenge (verified first: an unverified echo
   would confirm the endpoint to anyone). ``tokens_revoked`` -> written on the
   workspace's connection.
3. Any other ``event_callback`` -> resolve the connection of the installation it is
   delivered to (none served: logged, acked), then claim its ``event_id``.
4. A reply in a pending question's thread is its answer; any other human message
   bridges to its conversation; content the door cannot pass on gets its notice. An emoji a
   person puts on a message or takes off one goes to its conversation as a reaction. Ack 200.

The handler works inline so the 2xx lands inside Slack's 3-second window. An event
already handled is acked as a duplicate; one another delivery is handling now is
answered 503, so Slack retries it after that delivery finished. Any failure after the
claim releases it before re-raising, so Slack's retry reprocesses the event; the raise
surfaces as a loud 500.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.channels import MessageReactionIn
from tai42_contract.conversations import InboundRejectionReason
from tai42_kit.conversations.inbound_claim import DeliveryInFlightError

from tai42_channel_slack.channel_door import CHANNEL_DOOR_NAME, CHANNEL_NAME
from tai42_channel_slack.connection import SlackBot, bot_for_workspace, write_tokens_revoked
from tai42_channel_slack.correlation import (
    claim_delivery,
    settle_delivery,
    slack_thread_correlation_store,
    thread_key,
)
from tai42_channel_slack.inbound.files import bridge_files
from tai42_channel_slack.inbound.message_text import typed_text
from tai42_channel_slack.inbound.routing import bridge_message, bridge_reaction, refuse_content, resolve_answer
from tai42_channel_slack.inbound.verification import InboundRejectedError, read_verified_body

tai42_app.channels.declare_door(CHANNEL_NAME, __name__)

logger = logging.getLogger(__name__)

_RETRY_NUM_HEADER = "X-Slack-Retry-Num"

# Message subtypes whose top-level ``text`` is the participant's own words:
# ``me_message`` (a ``/me …`` post) and ``thread_broadcast`` (a threaded reply also
# posted to the channel, carrying ``thread_ts``). They route exactly like a plain
# message. Every other subtype's payload is not a participant utterance.
_PARTICIPANT_TEXT_SUBTYPES = frozenset({"me_message", "thread_broadcast"})

# A message that shares files, its ``text`` their caption.
_FILE_SUBTYPE = "file_share"

# The events of an emoji on an item, each with whether it says the emoji was taken off.
_REACTION_REMOVED = {"reaction_added": False, "reaction_removed": True}


@tai42_app.http.custom_route(
    "/inbound",
    door=CHANNEL_DOOR_NAME,
    methods=["POST"],
    summary="Slack Events API inbound door (signature-authenticated)",
    tags=["channels"],
    response_model=None,
    no_body_reason="Slack Events API webhook: url_verification challenge / vendor ack",
)
async def slack_inbound(request: Request) -> Response:
    """Receive a Slack Events API delivery, verify it, and route it.

    A reply in a pending question's thread answers it; any other human message goes
    to the bridge, and a person's emoji on a message, or its removal, to the reaction door.
    Unverifiable requests get a constant 401; a missing signing secret a logged 500. Verified
    traffic with nothing to do (the bot's own echoes and reactions, non-participant subtypes, a
    reaction on anything but a message) is acked 200 ``ignored``, and so is a blank message once its
    unreadable notice is sent (Slack needs a 2xx or it retries and disables the subscription).
    """
    try:
        raw = await read_verified_body(request)
    except InboundRejectedError as rejected:
        return rejected.response

    try:
        payload = json.loads(raw)
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)

    if payload.get("type") == "url_verification":
        challenge = payload.get("challenge")
        if not isinstance(challenge, str) or not challenge:
            return JSONResponse({"error": "url_verification without challenge"}, status_code=400)
        return JSONResponse({"challenge": challenge})

    if payload.get("type") != "event_callback":
        # A signed envelope we did not subscribe to (e.g. app_rate_limited) — ack
        # so Slack does not retry.
        return JSONResponse({"status": "ignored"})

    event_id = payload.get("event_id")
    if not isinstance(event_id, str) or not event_id:
        return JSONResponse({"error": "event_callback without event_id"}, status_code=400)

    return await _receive_event(payload, event_id, request.headers.get(_RETRY_NUM_HEADER))


async def _receive_event(payload: dict[str, Any], event_id: str, retry_num: str | None) -> Response:
    """Handle one verified ``event_callback`` as the bot it is delivered to, once per ``event_id``."""
    event = payload.get("event")
    if not isinstance(event, dict):
        raise ValueError("event_callback without an event object")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour

    if event.get("type") == "tokens_revoked":
        await write_tokens_revoked(payload["team_id"], event["tokens"].get("bot", []))
        return JSONResponse({"status": "accepted"})

    bot = await _installed_bot(payload, event_id)
    if bot is None:
        return JSONResponse({"status": "ignored"})

    try:
        claim = await claim_delivery(event_id)
    except DeliveryInFlightError:
        logger.info(
            "slack inbound event %s is being handled by another delivery; answered 503 (retry-num=%s)",
            event_id,
            retry_num,
        )
        return JSONResponse({"status": "in_flight"}, status_code=503)
    if claim is None:
        logger.info(
            "slack inbound duplicate event %s (retry-num=%s)",
            event_id,
            retry_num,
        )
        return JSONResponse({"status": "duplicate"})

    async with settle_delivery(claim):
        return await _process_event(bot, event, event_id)


async def _installed_bot(payload: dict[str, Any], event_id: str) -> SlackBot | None:
    """The bot of the installation an event is delivered to; ``None``, logged, where no connection serves it.

    The envelope's own ``team_id`` is the workspace the event occurred in, another one in a shared channel.
    An organisation-wide installation names no workspace.
    """
    authorizations = payload.get("authorizations")
    workspace_id = authorizations[0].get("team_id") if authorizations else None
    if not workspace_id:
        logger.warning("slack inbound event %s names no workspace it is installed in; dropped", event_id)
        return None
    return await bot_for_workspace(workspace_id)


def _is_bots_own(event: dict[str, Any], bot: SlackBot) -> bool:
    """Whether the event's user is the bot itself."""
    return event.get("user") == bot.bot_user_id


def _is_participants_message(event: dict[str, Any], bot: SlackBot) -> bool:
    """Whether the event is a message a participant wrote.

    The bot's own post echoes with a ``bot_id``, or with the bot's user id alone where a user token posted it.
    Every subtype but a file share and the participant-text ones (an edit, a deletion, a join, a pin) is no
    participant's utterance.
    """
    if event.get("type") != "message" or event.get("bot_id") is not None or _is_bots_own(event, bot):
        return False
    subtype = event.get("subtype")
    return subtype is None or subtype == _FILE_SUBTYPE or subtype in _PARTICIPANT_TEXT_SUBTYPES


async def _process_event(bot: SlackBot, event: dict[str, Any], event_id: str) -> Response:
    """Route one verified, claimed event: a reaction, a question's answer, else the conversation's own message."""
    if event.get("type") in _REACTION_REMOVED:
        return await _process_reaction(bot, event, event_id)
    if not _is_participants_message(event, bot):
        return JSONResponse({"status": "ignored"})

    channel = _conversation(event, event_id)
    if channel is None:
        return JSONResponse({"status": "ignored"})
    ts = _message_ts(event, event_id)
    quoted = _quoted_ts(event, ts)
    question = thread_key(bot.workspace_id, channel, quoted) if quoted is not None else None
    text = typed_text(event)

    # Told before the words are routed, and once: a redelivery finds the notice claimed.
    has_attachments = bool(event.get("attachments"))
    if has_attachments:
        await refuse_content(
            bot,
            channel,
            f"{event_id}-attachments",
            kind="attachments",
            reason=InboundRejectionReason.UNSUPPORTED_TYPE,
        )

    if event.get("subtype") == _FILE_SUBTYPE:
        # In a pending question's thread the words are the answer, so the files go without them, and first: a
        # fault among them raises while the question is still as it was.
        answers = question is not None and await slack_thread_correlation_store.get_correlation(question) is not None
        bridged = await bridge_files(
            event,
            bot,
            channel,
            event_id,
            caption=None if answers else text,
            medium_message_id=ts,
            reply_to_medium_message_id=quoted,
        )
        if not answers or text is None:
            return JSONResponse({"status": "accepted" if bridged else "ignored"})

    if text is None:
        if not has_attachments:
            await refuse_content(
                bot, channel, f"{event_id}-text", kind="text", reason=InboundRejectionReason.UNREADABLE
            )
        return JSONResponse({"status": "ignored"})

    if question is not None:
        return await resolve_answer(
            bot,
            question,
            text,
            channel,
            event_id,
            medium_message_id=ts,
            reply_to_medium_message_id=quoted,
        )
    return await bridge_message(bot, channel, text, event_id, medium_message_id=ts, reply_to_medium_message_id=None)


async def _process_reaction(bot: SlackBot, event: dict[str, Any], event_id: str) -> Response:
    """Hand a person's emoji on a message, or its removal, to the reaction door; any other reaction is ignored."""
    item = event["item"]
    if item["type"] != "message" or _is_bots_own(event, bot):
        return JSONResponse({"status": "ignored"})
    channel = _conversation(item, event_id)
    if channel is None:
        return JSONResponse({"status": "ignored"})
    reaction = MessageReactionIn(
        event_id=event_id,
        emoji=event["reaction"],
        removed=_REACTION_REMOVED[event["type"]],
        participant=event["user"],
        medium_message_id=_message_ts(item, event_id),
    )
    return await bridge_reaction(bot, channel, reaction)


def _conversation(message: dict[str, Any], event_id: str) -> str | None:
    """The conversation ``message`` stands in; ``None``, logged, where it names none."""
    channel = message.get("channel")
    if not isinstance(channel, str) or not channel:
        logger.warning("slack inbound event %s: no channel to reply to; not answered", event_id)
        return None
    return channel


def _quoted_ts(event: dict[str, Any], ts: str) -> str | None:
    """The ``ts`` of the message a thread reply quotes: its thread parent, or ``None``.

    A reply in a thread carries the parent's ``ts`` as ``thread_ts``; the parent message itself
    carries ``thread_ts == ts`` and quotes nothing, as does a message outside any thread.
    """
    thread_ts = event.get("thread_ts")
    return thread_ts if isinstance(thread_ts, str) and thread_ts and thread_ts != ts else None


def _message_ts(message: dict[str, Any], event_id: str) -> str:
    """The message's own ``ts``, the id a later quote of it or a reaction to it names.

    Slack sets it on every message event and on a reaction's message, so one without it raises
    ``ValueError`` (a 500 the door turns into Slack's retry), never a turn with no message id.
    """
    ts = message.get("ts")
    if not isinstance(ts, str) or not ts:
        raise ValueError(f"slack event {event_id} carries no message ts")
    return ts
