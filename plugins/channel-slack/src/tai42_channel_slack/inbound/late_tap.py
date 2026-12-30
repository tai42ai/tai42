"""What a person reads when they tap a button of a question that is over."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from starlette.responses import JSONResponse, Response

from tai42_channel_slack.blocks import authored_mrkdwn, text_section
from tai42_channel_slack.client import post_ephemeral
from tai42_channel_slack.connection import SlackBot
from tai42_channel_slack.form_views import UNAVAILABLE_LINE


async def tell_late_tap(bot: SlackBot, payload: Mapping[str, Any], line: str | None) -> Response:
    """Show the person who tapped, alone and in the tapped message's conversation, that the question is over.

    ``line`` is the caller's own; the platform's stands where they set none.
    """
    text = authored_mrkdwn(line if line is not None else UNAVAILABLE_LINE)
    await post_ephemeral(bot, payload["container"]["channel_id"], payload["user"]["id"], text, text_section(text))
    return JSONResponse({"status": "unavailable"})
