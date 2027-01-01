"""A field's change and the Back button of an open form: acknowledged at once, their work done in the view's turn."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from starlette.background import BackgroundTask
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.interactions import FieldChangedEvent, FormReactionError, FormReactionHandlerError

from tai42_channel_slack.connection import SlackBot
from tai42_channel_slack.correlation import QuestionRecord, ViewRecord, get_view, save_view
from tai42_channel_slack.form_answer import split_block_id
from tai42_channel_slack.inbound.form_paint import gone, paint, read_form, redrawn, update_failed_line
from tai42_channel_slack.view_lock import ViewTurn, arrive, held
from tai42_channel_slack.view_update import (
    answer_of,
    field_line,
    with_entries,
    with_lines,
    with_update,
)

logger = logging.getLogger(__name__)


async def field_changed(bot: SlackBot, payload: Mapping[str, Any]) -> Response:
    """Acknowledge a field's change; its reaction and the redraw follow the response."""
    turn = await arrive(payload["view"]["id"])
    return _acknowledged(BackgroundTask(_change, bot, payload, turn))


async def back_pressed(bot: SlackBot, payload: Mapping[str, Any]) -> Response:
    """Acknowledge the review page's Back button; the fields are drawn again after the response."""
    turn = await arrive(payload["view"]["id"])
    return _acknowledged(BackgroundTask(_back, bot, payload, turn))


def _acknowledged(work: BackgroundTask) -> Response:
    return JSONResponse({"status": "accepted"}, background=work)


async def _change(bot: SlackBot, payload: Mapping[str, Any], turn: ViewTurn) -> None:
    """Take the payload's entries, run the changed field's reaction where it has one, and redraw the view."""
    shown = payload["view"]
    async with held(turn):
        form = await read_form(turn.view_id)
        if form is None:
            await paint(bot, shown, await gone(bot.workspace_id, shown))
            return
        question = form.question
        view = with_entries(question, form.view, shown["state"]["values"], paints=turn.paints).view
        # A count goes with the paint that draws its field anew.
        await save_view(replace(view, counts=form.view.counts))
        name, _ = split_block_id(payload["actions"][0]["block_id"])

        update: dict[str, Any] = {}
        lines = []
        if name in ((question.reactions or {}).get("field_changed") or ()):
            try:
                update = await _reaction(question, view, name)
                lines = [field_line(field, text) for field, text in (update.get("errors") or {}).items()]
            except Exception as exc:
                # The reaction logged its handler's failure.
                if not isinstance(exc, FormReactionHandlerError):
                    logger.exception(
                        "slack interactive: the reaction of form %s to field %r failed", question.interaction_id, name
                    )
                reason = exc.reason if isinstance(exc, FormReactionError) else ""
                lines = [await update_failed_line(view, reason=reason, about=name)]

        # A Submit may have written its stage while the reaction ran.
        standing = await get_view(turn.view_id)
        if standing is None:
            await paint(bot, shown, await gone(bot.workspace_id, shown))
            return
        painting = await redrawn(
            question,
            view,
            lambda before: with_lines(with_update(question, before, update), lines),
            stage=standing.stage,
            refused_stage=standing.stage,
            about=name,
        )
        await paint(bot, shown, painting, writes_stage=False)


async def _reaction(question: QuestionRecord, view: ViewRecord, name: str) -> dict[str, Any]:
    return await tai42_app.interactions.react(
        question.interaction_id, FieldChangedEvent(field=name), answer_of(question, view)
    )


async def _back(bot: SlackBot, payload: Mapping[str, Any], turn: ViewTurn) -> None:
    """Draw the fields again from the record, every entry kept."""
    shown = payload["view"]
    async with held(turn):
        form = await read_form(turn.view_id)
        if form is None:
            await paint(bot, shown, await gone(bot.workspace_id, shown))
            return
        # A Submit made meanwhile keeps the view.
        stage = "waiting" if form.view.stage == "waiting" else "fields"
        view = with_entries(form.question, form.view, {}, paints=turn.paints).view
        painting = await redrawn(form.question, view, lambda before: before, stage=stage, refused_stage=stage)
        await paint(bot, shown, painting)
