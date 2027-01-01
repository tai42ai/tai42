"""A form's Submit: answered with its outcome, or at once with a waiting view its outcome replaces."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from starlette.background import BackgroundTask
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.channels import InboundAnswerOutcome, InboundAnswerResult, InboundBridge
from tai42_contract.conversations import ResolvedReplyTexts, refused_answer_text
from tai42_contract.interactions import (
    FormReactionError,
    FormReactionHandlerError,
    FormShapeError,
    FormShapeKind,
    QuestionFormat,
    SubmittedEvent,
    shape_reply,
)
from tai42_kit.interactions import entered_form

from tai42_channel_slack.connection import SlackBot
from tai42_channel_slack.correlation import (
    QuestionRecord,
    ViewLine,
    ViewRecord,
    mark_waiting,
    save_view,
    slack_form_correlation_store,
)
from tai42_channel_slack.form_answer import split_block_id
from tai42_channel_slack.form_views import review_page, sent_view, waiting_view
from tai42_channel_slack.forms import shown_fields, wording_chapter
from tai42_channel_slack.inbound.form_paint import (
    Painting,
    gone,
    paint,
    read_form,
    redrawn,
    update_failed_line,
    written,
)
from tai42_channel_slack.replies import conversation_replies
from tai42_channel_slack.view_lock import ViewTurn, arrive, held
from tai42_channel_slack.view_update import (
    answer_of,
    laid,
    refusal_line,
    with_entries,
    with_lines,
    with_update,
    writes_answer,
)

logger = logging.getLogger(__name__)


async def form_submitted(bot: SlackBot, payload: Mapping[str, Any]) -> Response:
    """Answer a Submit within Slack's three seconds.

    With no act of the view before it and no submit check to run, the answer is the outcome itself. Else it is
    the waiting view, and the outcome is painted over it once the view's turn came and the check ran.
    """
    shown = payload["view"]
    form = await read_form(shown["id"])
    if form is None:
        return _update((await gone(bot.workspace_id, shown)).modal)
    reviewed = form.view.stage == "review"
    turn = await arrive(shown["id"])
    if turn.free and not _has_submit_check(form.question):
        async with held(turn):
            return await _answered(bot, shown, await _outcome(bot, shown, turn, reviewed=reviewed))
    await mark_waiting(shown["id"])
    return _update(
        waiting_view(form.question, form.view),
        background=BackgroundTask(_finish, bot, shown, turn, reviewed=reviewed),
    )


async def _answered(bot: SlackBot, shown: Mapping[str, Any], outcome: Painting) -> Response:
    """The response that draws ``outcome``; a sent answer closes the view."""
    if outcome.stage == "sent":
        return Response()
    if not await written(outcome):
        outcome = await gone(bot.workspace_id, shown)
    return _update(outcome.modal)


async def _finish(bot: SlackBot, shown: Mapping[str, Any], turn: ViewTurn, *, reviewed: bool) -> None:
    """Do the work of a Submit answered with the waiting view, and paint its outcome."""
    async with held(turn):
        await paint(bot, shown, await _outcome(bot, shown, turn, reviewed=reviewed))


def _update(modal: dict[str, Any], *, background: BackgroundTask | None = None) -> Response:
    return JSONResponse({"response_action": "update", "view": modal}, background=background)


async def _outcome(bot: SlackBot, shown: Mapping[str, Any], turn: ViewTurn, *, reviewed: bool) -> Painting:
    """Take the entries, judge them, and forward the answer; what the person is shown of it.

    ``reviewed`` is whether the review page was what they submitted.
    """
    form = await read_form(turn.view_id)
    if form is None:
        return await gone(bot.workspace_id, shown)
    question = form.question
    taken = with_entries(question, form.view, shown["state"]["values"], paints=turn.paints)
    view = taken.view if reviewed else replace(taken.view, form_wrote=not taken.whole)
    # A count goes with the paint that draws its field anew.
    if not await save_view(replace(view, counts=form.view.counts)):
        return await gone(bot.workspace_id, shown)
    unread = None if reviewed else await _not_yet_shown(question, view, shown)
    if unread is not None:
        return unread
    answer = answer_of(question, view)
    update: dict[str, Any] = {}
    if _has_submit_check(question):
        try:
            update = await tai42_app.interactions.react(question.interaction_id, SubmittedEvent(), answer)
        except Exception as exc:
            # The reaction logged its handler's failure.
            if not isinstance(exc, FormReactionHandlerError):
                logger.exception("slack interactive: the submit check of form %s failed", question.interaction_id)
            reason = exc.reason if isinstance(exc, FormReactionError) else ""
            return await _fields_again(question, view, failed=await update_failed_line(view, reason=reason))
    refused = await _refusals(question, view, answer, update)
    if refused:
        return await _fields_again(question, view, update, refused)
    return await _forwarded(bot, shown, question, view, update)


async def _forwarded(
    bot: SlackBot, shown: Mapping[str, Any], question: QuestionRecord, view: ViewRecord, update: Mapping[str, Any]
) -> Painting:
    """Forward the answer under the submit check's ``update``, and what the person is shown of it."""
    try:
        result = await _forward(bot, question, view, laid(answer_of(question, view), update))
    except Exception:
        logger.exception("slack interactive: the answer of form %s was not forwarded", question.interaction_id)
        return await _fields_again(question, view, update, failed=await update_failed_line(view))
    match result.outcome:
        case InboundAnswerOutcome.FORWARDED:
            return Painting("sent", sent_view(question, view), None)
        case InboundAnswerOutcome.BRIDGED_KEPT:
            return Painting("sent", sent_view(question, view), view)
        case InboundAnswerOutcome.RETRY_KEPT:
            sentence = await _refused_sentence(view, result)
            return await _fields_again(question, view, update, [(result.retry_field, sentence)])
        case InboundAnswerOutcome.BRIDGED | InboundAnswerOutcome.NO_CORRELATION:
            return await gone(bot.workspace_id, shown)


async def _not_yet_shown(question: QuestionRecord, view: ViewRecord, shown: Mapping[str, Any]) -> Painting | None:
    """What the submitted fields call for before their answer counts: a field they show, the review page, or nothing."""
    if not _drawn_fields(shown).issuperset(shown_fields(question, view.values)):
        return await _fields_again(question, view)
    if review_page(question) is not None:
        return await redrawn(question, view, lambda before: before, stage="review", refused_stage="fields")
    return None


async def _refusals(
    question: QuestionRecord, view: ViewRecord, answer: dict[str, Any], update: Mapping[str, Any]
) -> list[tuple[str, str]]:
    """Each field refused before the forward, with its sentence.

    The submit check's errors, else the broken shapes of an answer the form wrote into; an answer the person
    alone made is the answer door's to judge.
    """
    if update.get("errors"):
        return list(update["errors"].items())
    if not (view.form_wrote or writes_answer(update)):
        return []
    broken = tai42_app.interactions.form_shape_errors(_question_format(question), laid(answer, update))
    if not broken:
        return []
    replies = await conversation_replies(view.workspace_id, view.conversation)
    return [(error.field, _shape_sentence(question, error, replies)) for error in broken]


async def _fields_again(
    question: QuestionRecord,
    view: ViewRecord,
    update: Mapping[str, Any] | None = None,
    sentences: Sequence[tuple[str | None, str]] = (),
    *,
    failed: ViewLine | None = None,
) -> Painting:
    """The fields redrawn with the check's ``update``, each of ``sentences`` under the field it names."""

    def write(before: ViewRecord) -> ViewRecord:
        after = with_update(question, before, update or {})
        lines = [refusal_line(question, after, name, text) for name, text in sentences]
        return with_lines(after, lines if failed is None else [*lines, failed])

    return await redrawn(question, view, write, stage="fields", refused_stage="fields")


async def _forward(
    bot: SlackBot, question: QuestionRecord, view: ViewRecord, answer: dict[str, Any]
) -> InboundAnswerResult:
    """Hand the answer to the shared answer ladder; a bridged one enters the question's own conversation."""
    return await tai42_app.channels.handle_inbound_answer(
        channel_id="slack",
        correlation_key=question.interaction_id,
        answer=answer,
        store=slack_form_correlation_store,
        bridge=InboundBridge(
            channel_id="slack",
            our_identity=bot.workspace_id,
            client_address=view.conversation,
            cap_key=view.conversation,
            provider_message_id=view.view_id,
            # A Submit names a view and no message, so nothing can quote it and it quotes none.
            medium_message_id=None,
            reply_to_medium_message_id=None,
            bridge_text=entered_form(answer, question.schema, view.time_zone).text,
            owns_retry_notice=True,
        ),
    )


def _has_submit_check(question: QuestionRecord) -> bool:
    return bool((question.reactions or {}).get("submitted"))


def _drawn_fields(shown: Mapping[str, Any]) -> set[str]:
    return {split_block_id(block["block_id"])[0] for block in shown["blocks"] if block["type"] == "input"}


def _question_format(question: QuestionRecord) -> QuestionFormat:
    """The question as the answer door checks an answer against it."""
    data = {key: held for key, held in (("values", question.values), ("options", question.options)) if held}
    return tai42_app.interactions.question_format(
        "form",
        schema=question.schema,
        data=data or None,
        pages=question.pages,
        reactions=question.reactions,
        time_zone=question.time_zone,
    )


def _shape_sentence(question: QuestionRecord, error: FormShapeError, replies: ResolvedReplyTexts) -> str:
    """The caller's word for a field left empty or filled wrong, else the conversation's reply for its broken shape."""
    words = (wording_chapter(question, "form").get("fields") or {}).get(error.field) or {}
    word = words.get("required" if error.kind is FormShapeKind.REQUIRED else "invalid")
    if word:
        return word
    reply = shape_reply(error.kind, error.params)
    return replies.text(reply.code, **reply.tokens)


async def _refused_sentence(view: ViewRecord, result: InboundAnswerResult) -> str:
    """The conversation's reply for a refused answer, the door's reason in it."""
    replies = await conversation_replies(view.workspace_id, view.conversation)
    return refused_answer_text(replies, result.retry_reason, closed=False)
