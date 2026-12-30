"""A tap on an option button of a message: a question's option answers it, a reply option is the person's message."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from starlette.responses import JSONResponse, Response

from tai42_channel_slack.blocks import decode_reply_value, is_select_action
from tai42_channel_slack.connection import SlackBot
from tai42_channel_slack.correlation import slack_thread_correlation_store, thread_key
from tai42_channel_slack.inbound.late_tap import tell_late_tap
from tai42_channel_slack.inbound.routing import resolve_answer


async def option_tapped(bot: SlackBot, payload: Mapping[str, Any]) -> Response:
    """Resolve an option tap to the text it submits, as a reply in the tapped message's thread.

    A question's option carries its text as the button's ``value``; on a question that is over it tells the
    person so. A reply option's ``value`` also carries the author's option id, which rides the turn as
    ``params.reply_id``; with no question pending on its message it enters the conversation. The tapped
    message is the one the reply quotes. A tap that names no value or no message is acked and ignored.
    """
    action = payload["actions"][0]
    value = action.get("value")
    container = payload["container"]
    message_ts = container.get("message_ts")
    if not value or not message_ts:
        return JSONResponse({"status": "ignored"})
    channel = container["channel_id"]
    key = thread_key(bot.workspace_id, channel, message_ts)
    params: dict[str, str] | None = None
    if is_select_action(action["action_id"]):
        text = value
        if await slack_thread_correlation_store.get_correlation(key) is None:
            return await tell_late_tap(bot, payload, None)
    else:
        text, reply_id = decode_reply_value(value)
        params = {"reply_id": reply_id} if reply_id else None
    return await resolve_answer(
        bot,
        key,
        text,
        channel,
        # A tap has no event id; its own ``action_ts`` tells it from another tap of the same button.
        action["action_ts"],
        medium_message_id=None,
        reply_to_medium_message_id=message_ts,
        params=params,
    )
