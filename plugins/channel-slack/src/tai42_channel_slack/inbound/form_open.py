"""The tap on a form question's button: the form opens for the person, with a view record of its own."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from starlette.responses import JSONResponse, Response

from tai42_channel_slack.client import open_modal_view, user_time_zone
from tai42_channel_slack.connection import SlackBot
from tai42_channel_slack.correlation import QuestionRecord, get_question, open_view
from tai42_channel_slack.form_blocks import form_properties
from tai42_channel_slack.forms import fields_view, start_view
from tai42_channel_slack.inbound.late_tap import tell_late_tap

logger = logging.getLogger(__name__)


async def open_form(bot: SlackBot, payload: Mapping[str, Any]) -> Response:
    """Open the question's form for the person who tapped, or tell them the question is over.

    The view starts from the question's record and is held under the id Slack gives it. A failed ``views.open``
    raises, and nothing is held.
    """
    interaction_id = payload["actions"][0]["value"]
    question = await get_question(interaction_id)
    if question is None:
        logger.info("slack interactive: form %s is over; the person who tapped is told", interaction_id)
        return await tell_late_tap(bot, payload)
    zone = await _view_time_zone(bot, payload, question)
    # Slack names the view as it opens it.
    view = start_view(
        question,
        view_id="",
        workspace_id=bot.workspace_id,
        conversation=payload["container"]["channel_id"],
        time_zone=zone,
    )
    view_id = await open_modal_view(bot, payload["trigger_id"], fields_view(question, view))
    await open_view(replace(view, view_id=view_id))
    return JSONResponse({"status": "opened"})


async def _view_time_zone(bot: SlackBot, payload: Mapping[str, Any], question: QuestionRecord) -> str | None:
    """The zone the form's moments are entered in: the person's own, else the question's.

    Slack names no zone with an entry, so the person's is read from their account, and only for a form that
    asks for a moment.
    """
    specs = form_properties(question.schema).values()
    if not any(spec.get("format") == "date-time" for spec in specs):
        return question.time_zone
    return await user_time_zone(bot, payload["user"]["id"]) or question.time_zone
