"""The claim of an answer to a ticketed question: the one path an answer over a channel or a callback link is recorded.

The ticket is the authorization. Single use is the claim's own: it is won once, and an answer that finds the
question ended is told how it ended.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any, Final

from tai42_contract.channels import AnswerClaim, AnswerClaimOutcome
from tai42_contract.conversations import door_channel
from tai42_contract.interactions import (
    AnswerFormat,
    AnswerMismatchError,
    FormReactionClosedError,
    FormReactionHandlerError,
    InteractionResponse,
    InteractionState,
    QuestionFormat,
)
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.access_control.deployment import PLATFORM_PROVENANCE_PREFIX
from tai42_skeleton.conversations import manual_inbound
from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.drawn_replies import DrawnReplies
from tai42_skeleton.conversations.reply_to import resolve_ask_reply_to
from tai42_skeleton.conversations.route_settings import named_route_settings
from tai42_skeleton.conversations.send_models import AskReply
from tai42_skeleton.conversations.settings import conversations_settings
from tai42_skeleton.conversations.turn.routing import _masks_reply
from tai42_skeleton.interactions.answer_check import (
    FormFieldRefusedError,
    check_answer,
    read_reply_text,
    refusal_text,
    refused_fields_text,
)
from tai42_skeleton.interactions.caller_ask import CALLER_ASK_RESOLUTION_REFUSED, is_caller_ask
from tai42_skeleton.interactions.continuation_timing import continuation_due_timing
from tai42_skeleton.interactions.declined_submit import SubmittedCheckRejectedError
from tai42_skeleton.interactions.expiry import expired_refusal
from tai42_skeleton.interactions.form_shape_words import row_labels
from tai42_skeleton.interactions.question_format import stored_question
from tai42_skeleton.interactions.reaction import enforce_submitted_check
from tai42_skeleton.interactions.settings import interactions_settings, interactions_store_configured
from tai42_skeleton.interactions.store import InteractionStore, ttl
from tai42_skeleton.interactions.withdrawal import withdrawn_mark_refusal
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.interactions import _claim_storable_answer, _let_the_run_go_on

__all__ = ["EXTERNAL_CALLBACK_ANSWERED_BY", "claim_typed_answer", "resolve_claim", "ticket_of"]

logger = logging.getLogger(__name__)

# Recorded as the answerer of an answer claimed by its question's ticket.
EXTERNAL_CALLBACK_ANSWERED_BY: Final[str] = f"{PLATFORM_PROVENANCE_PREFIX}external-callback"


def ticket_of(callback_url: str) -> str:
    """The ticket a minted callback URL ends with."""
    return callback_url.rsplit("/", 1)[-1]


async def resolve_claim(ticket: str) -> tuple[str, InteractionState | None] | None:
    """The interaction ``ticket`` names and its state, ``None`` for a state gone; ``None`` for a ticket of nothing.

    With no store configured no question can exist, so every ticket is one of nothing.
    """
    if not interactions_store_configured():
        return None
    settings = interactions_settings()
    store = InteractionStore(settings.key_prefix)
    async with client_ctx(RedisClient, settings.redis) as r:
        interaction_id = await store.resolve_ticket(r, ticket)
        if interaction_id is None:
            return None
        return interaction_id, await store.get_state(r, interaction_id)


async def claim_typed_answer(
    interaction_id: str,
    state: InteractionState | None,
    answer: Any,
    *,
    ticket: str,
    params: dict[str, str] | None,
    medium_message_id: str | None,
    reply_to_medium_message_id: str | None,
    replies: DrawnReplies,
    refusal_bridged: bool = False,
) -> AnswerClaim:
    """Check ``answer`` against the question ``state`` holds, then claim it atomically and record it.

    ``ticket`` and ``state`` are :func:`resolve_claim`'s. A ``free`` ask's reply text is read by the reply
    reader; the answer recorded is the one the stored format's check returns. ``params``, the channel's opaque
    enrichment, and the two medium ids (the reply's own and that of the message it quoted) ride the stored
    :class:`InteractionResponse`. A refusal's reason is one of the ``replies``. A refused answer is announced on a
    manual thread, unless ``refusal_bridged``: the caller then hands it to the conversation as a message, which is
    announced as one.
    """
    claim = await _claim_or_refuse(
        interaction_id,
        state,
        answer,
        ticket=ticket,
        params=params,
        medium_message_id=medium_message_id,
        reply_to_medium_message_id=reply_to_medium_message_id,
        replies=replies,
    )
    if claim.outcome is AnswerClaimOutcome.REFUSED and not refusal_bridged:
        manual_inbound.announce_refused_reply(
            interaction_id,
            answer,
            claim,
            params=params,
            medium_message_id=medium_message_id,
            reply_to_medium_message_id=reply_to_medium_message_id,
        )
    return claim


async def _claim_or_refuse(
    interaction_id: str,
    state: InteractionState | None,
    answer: Any,
    *,
    ticket: str,
    params: dict[str, str] | None,
    medium_message_id: str | None,
    reply_to_medium_message_id: str | None,
    replies: DrawnReplies,
) -> AnswerClaim:
    """How the claim of ``answer`` ends; what each argument is :func:`claim_typed_answer` says."""
    settings = interactions_settings()
    store = InteractionStore(settings.key_prefix)
    async with client_ctx(RedisClient, settings.redis) as r:
        if state is None:
            return await _ended(r, store, interaction_id, None, replies)
        if is_caller_ask(state):
            return AnswerClaim(AnswerClaimOutcome.CALLER_ASK, reason=CALLER_ASK_RESOLUTION_REFUSED)
        if state.status != "pending":
            return await _ended(r, store, interaction_id, state, replies)

        request = state.request
        question = stored_question(request)
        try:
            if question.answer_format is AnswerFormat.FREE:
                answer = read_reply_text(question, answer)
            answer = check_answer(question, answer)
        except AnswerMismatchError as exc:
            reason = await _mismatch_reason(exc, question, replies)
            return AnswerClaim(AnswerClaimOutcome.REFUSED, reason=reason, field=exc.field)

        # Run here whatever the sender ran first: a sender's own check never stands in for it.
        try:
            await enforce_submitted_check(interaction_id, request.answer_format, request.format_payload, answer)
        except SubmittedCheckRejectedError as exc:
            schema = (question.format_payload or {})["schema"]
            reason = refused_fields_text(exc.errors, schema, answer)
            return AnswerClaim(AnswerClaimOutcome.REFUSED, reason=reason, errors=exc.errors)
        except FormReactionClosedError as exc:
            now = await store.get_state(r, interaction_id)
            if now is not None and now.status == "pending":
                logger.info("interaction %s takes no submission: %s", interaction_id, exc)
                return AnswerClaim(AnswerClaimOutcome.CLOSED, reason=await replies.text("question_unavailable"))
            return await _ended(r, store, interaction_id, now, replies)
        except FormReactionHandlerError:
            return AnswerClaim(AnswerClaimOutcome.HANDLER_FAILED, reason=await replies.text("form_submit_failed"))

        response = InteractionResponse(
            interaction_id=interaction_id,
            answer=answer,
            answered_by=EXTERNAL_CALLBACK_ANSWERED_BY,
            answered_at=datetime.now(UTC),
            params=params or None,
            medium_message_id=medium_message_id,
            reply_to_medium_message_id=reply_to_medium_message_id,
        )
        return await _record(r, store, ticket, state, response, replies)


async def _mismatch_reason(refused: AnswerMismatchError, question: QuestionFormat, replies: DrawnReplies) -> str:
    """Why the answer was refused, led by the rows of the form's lists the refused field stands in."""
    text = await refusal_text(refused, replies)
    if not isinstance(refused, FormFieldRefusedError):
        return text
    rows = row_labels(refused.place, (question.format_payload or {}).get("wording"))
    return f"{', '.join(rows)}: {text}" if rows else text


async def _record(
    r: Any,
    store: InteractionStore,
    ticket: str,
    state: InteractionState,
    response: InteractionResponse,
    replies: DrawnReplies,
) -> AnswerClaim:
    """Claim ``response`` for its question and, where this call won, record the reply and let the run go on.

    The reply's medium id is written as the conversation's newest inbound before the claim, so the run the
    claim wakes reads it.
    """
    interaction_id = response.interaction_id
    settings = interactions_settings()
    if response.medium_message_id is not None:
        await _record_newest_inbound(interaction_id, response.medium_message_id)
    due_horizon, due_first_attempt_at_ms = (
        continuation_due_timing(settings) if state.request.mode == "async" else (None, None)
    )
    try:
        claimed = await _claim_storable_answer(
            store,
            r,
            response,
            state.group_id,
            ttl.reply_ttl(state.request, settings.blocking_grace_seconds),
            ticket=ticket,
            ticket_ttl=settings.idle_ttl_seconds,
            continuation_horizon=due_horizon,
            continuation_first_attempt_at_ms=due_first_attempt_at_ms,
        )
    except BadRequestError as exc:
        reason = await replies.text("answer_schema", detail=exc.message)
        return AnswerClaim(AnswerClaimOutcome.REFUSED, reason=reason)
    if not claimed:
        return await _ended(r, store, interaction_id, await store.get_state(r, interaction_id), replies)
    await _record_ask_reply(response)
    await _let_the_run_go_on(store, r, state.request, response)
    return AnswerClaim(AnswerClaimOutcome.ANSWERED)


async def _ended(
    r: Any, store: InteractionStore, interaction_id: str, state: InteractionState | None, replies: DrawnReplies
) -> AnswerClaim:
    """How a question no longer pending ended; one no state is held of is withdrawn while its mark stands, else gone."""
    if state is None:
        withdrawn = await withdrawn_mark_refusal(r, store, interaction_id)
        if withdrawn is not None:
            logger.info("an answer came too late: %s", withdrawn)
            return AnswerClaim(AnswerClaimOutcome.WITHDRAWN, reason=await replies.text("question_unavailable"))
        return AnswerClaim(AnswerClaimOutcome.GONE)
    if expired_refusal(interaction_id, state) is not None:
        return AnswerClaim(AnswerClaimOutcome.GONE)
    return AnswerClaim(AnswerClaimOutcome.ALREADY_ANSWERED)


async def _record_newest_inbound(interaction_id: str, medium_message_id: str) -> None:
    """Write a reply's medium id as its conversation's newest inbound, before its answer is claimed.

    The conversation is the one the ask's send record was sent on. Without a conversations store,
    or with no send record for the ask, there is no conversation to key it by and nothing is
    written; the won claim's :func:`_record_ask_reply` logs that outcome. A store fault raises:
    nothing is claimed yet, so the answer is refused rather than waking a run on a fact never written.
    """
    if conversations_settings().in_memory:
        return
    manager = get_conversations_manager()
    records = manager.records
    _, record = await records.ask_send_record(interaction_id)
    if record is None:
        return
    channel = door_channel(record.door)
    if channel is None or record.our_identity is None:
        raise ValueError(f"send record {record.message_id} of ask {interaction_id} carries no channel and our_identity")
    settings = await named_route_settings(manager, record.route_name, records.settings)
    await records.record_newest_inbound(
        channel,
        record.our_identity,
        record.client_address,
        medium_message_id,
        retention_ttl_seconds=settings.answer_retention_ttl_seconds,
    )


async def _record_ask_reply(response: InteractionResponse) -> None:
    """Write a claimed channel reply onto the send record that carried its ask, and announce it on a manual thread.

    The message the reply quoted, when it quoted one, is resolved from the ask's thread and written
    beside the answer as ``reply_to``. Nothing is looked up without a conversations store. An ask
    sent outside any conversation has no send record (DEBUG); a record removed with its forgotten
    thread is a WARNING. A store fault, the quote's read and the announce's reads included, and a route
    that is gone are logged at ERROR and not raised: the claim is already won and the answer goes on to
    its waiter and continuation, which a raise here would not undo.
    """
    if conversations_settings().in_memory:
        return
    interaction_id = response.interaction_id
    try:
        reply_to = await resolve_ask_reply_to(interaction_id, response.reply_to_medium_message_id)
        reply = AskReply(
            answer=response.answer,
            medium_message_id=response.medium_message_id,
            reply_to=reply_to,
            answered_at=datetime.now(UTC),
        )
        outcome, message_id, written = await get_conversations_manager().records.record_ask_reply(
            interaction_id, reply, _masks_reply
        )
        if written is not None:
            await manual_inbound.announce_manual_answer(written, params=response.params)
    except Exception:
        logger.exception("ask reply for interaction %s not recorded or not announced", interaction_id)
        return
    if outcome == "unknown":
        logger.debug("ask reply for interaction %s: no send record carries its ask", interaction_id)
    elif outcome == "gone":
        logger.warning(
            "ask reply for interaction %s not recorded: its send record %s is gone (its thread was forgotten)",
            interaction_id,
            message_id,
        )
