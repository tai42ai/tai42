"""How an act paints an open form: every view is built from the record first, then painted, then written."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from tai42_contract.interactions import FormReactionError, FormReactionHandlerError

from tai42_channel_slack.client import update_modal_view
from tai42_channel_slack.connection import SlackBot
from tai42_channel_slack.correlation import (
    QuestionRecord,
    Stage,
    ViewLine,
    ViewRecord,
    get_question,
    get_view,
    save_view,
)
from tai42_channel_slack.form_blocks import FormSchemaError
from tai42_channel_slack.form_views import review_page, review_view, sent_view, unavailable_view, waiting_view
from tai42_channel_slack.forms import fields_view, view_conversation
from tai42_channel_slack.replies import conversation_replies
from tai42_channel_slack.view_update import with_lines

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OpenForm:
    """An open form's two records, read together."""

    question: QuestionRecord
    view: ViewRecord


@dataclass(frozen=True)
class Painting:
    """A built view, and the record to write once it is painted, ``None`` where the form's records are gone."""

    stage: Stage
    modal: dict[str, Any]
    record: ViewRecord | None


async def read_form(view_id: str) -> OpenForm | None:
    """The open form of ``view_id``, or ``None`` once its question ended or lapsed."""
    view = await get_view(view_id)
    question = await get_question(view.interaction_id) if view is not None else None
    if view is None or question is None:
        return None
    return OpenForm(question=question, view=view)


def painting_of(question: QuestionRecord, view: ViewRecord, stage: Stage) -> Painting:
    """``view`` drawn at ``stage``.

    Raises :class:`FormSchemaError` where Slack cannot draw the record at any stage the form has, so a record
    that is written can always be drawn.
    """
    modals = {
        "fields": fields_view(question, view),
        "waiting": waiting_view(question, view),
        "sent": sent_view(question, view),
    }
    if review_page(question) is not None:
        modals["review"] = review_view(question, view)
    paints = view.paints + 1
    lines = view.lines
    if stage == "fields":
        lines = tuple(replace(line, painted=paints) if line.painted is None else line for line in lines)
    return Painting(stage, modals[stage], replace(view, paints=paints, lines=lines))


async def update_failed_line(view: ViewRecord, *, reason: str = "", about: str | None = None) -> ViewLine:
    """The line over a form that could not be updated, ``about`` the field whose change failed."""
    replies = await conversation_replies(view.workspace_id, view.conversation)
    return ViewLine(field=None, text=replies.text("form_update_failed", reason=reason), about=about, painted=None)


async def reaction_failed_line(view: ViewRecord, failure: Exception, *, act: str, about: str | None = None) -> ViewLine:
    """The update-failed line of a reaction that raised ``failure``, logged as ``act``.

    A handler's failure is logged by the reaction itself. Any other refusal is logged by its kind alone: its
    sentence can quote what the person typed.
    """
    if not isinstance(failure, FormReactionError):
        logger.error("slack interactive: %s failed", act, exc_info=failure)
        return await update_failed_line(view, about=about)
    if not isinstance(failure, FormReactionHandlerError):
        logger.error("slack interactive: %s failed: %s", act, type(failure).__name__)
    return await update_failed_line(view, reason=failure.reason, about=about)


async def redrawn(
    question: QuestionRecord,
    view: ViewRecord,
    write: Callable[[ViewRecord], ViewRecord],
    *,
    stage: Stage,
    refused_stage: Stage,
    about: str | None = None,
) -> Painting:
    """``view`` with the act's ``write`` on it, drawn at ``stage``.

    A write Slack cannot draw is logged and left out whole: ``view`` is drawn as it was at ``refused_stage``, the
    update-failed line on it, ``about`` the field whose change it was.
    """
    try:
        return painting_of(question, write(view), stage)
    except FormSchemaError:
        logger.exception("slack interactive: form %s was given an update it cannot draw", question.interaction_id)
        failed = with_lines(view, [await update_failed_line(view, about=about)])
        return painting_of(question, failed, refused_stage)


async def gone(workspace_id: str | None, payload_view: Mapping[str, Any]) -> Painting:
    """The view of a form whose question is over, drawn from the view the payload carries.

    ``workspace_id`` is the workspace whose bot serves the act, ``None`` where the payload names none.
    """
    replies = await conversation_replies(workspace_id, view_conversation(payload_view))
    return Painting("unavailable", unavailable_view(payload_view, replies.text("question_unavailable")), None)


async def paint(
    bot: SlackBot, payload_view: Mapping[str, Any], painting: Painting, *, writes_stage: bool = True
) -> None:
    """Paint the open view, then write its record; a question that ended meanwhile is drawn as over.

    A failed ``views.update`` raises, the record left as it was. ``writes_stage`` false keeps a stage written
    meanwhile.
    """
    view_id = payload_view["id"]
    await update_modal_view(bot, view_id, painting.modal)
    if not await written(painting, writes_stage=writes_stage):
        await update_modal_view(bot, view_id, (await gone(bot.workspace_id, payload_view)).modal)


async def written(painting: Painting, *, writes_stage: bool = True) -> bool:
    """Write what was painted; ``False`` where the question ended meanwhile."""
    if painting.record is None:
        return True
    return await save_view(painting.record, stage=painting.stage if writes_stage else None)
