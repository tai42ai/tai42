"""The answer door: claim a pending question with the visitor's answer, in-process.

Applies how the claim ended as the status policy.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import DeclaredRouteMetadata, tai42_app
from tai42_contract.channels import AnswerClaim, AnswerClaimOutcome
from tai42_contract.conversations import refusal_reason
from tai42_contract.locale import accept_language_locale
from tai42_kit.conversations.entry_params import OverBoundParamsMode, bound_entry_params

from tai42_channel_web.channel_door import CHANNEL_DOOR_NAME, CHANNEL_NAME
from tai42_channel_web.chat_settings import chat_settings
from tai42_channel_web.reply_texts import chat_replies
from tai42_channel_web.routes.callback_pin import pin_stored_callback
from tai42_channel_web.routes.dtos import AnswerResultResponse, _answer_refusal
from tai42_channel_web.routes.envelope import _error, _json_body, _ok
from tai42_channel_web.routes.limits import CHAT_RATE_LIMIT_BUDGET, CHAT_RATE_LIMIT_FAMILY
from tai42_channel_web.routes.question_access import peek_answerable_question, question_gone
from tai42_channel_web.routes.session_access import (
    _named_identity,
    _session,
    _visitor_refusal,
)
from tai42_channel_web.settings import WebSettings, web_settings
from tai42_channel_web.store.connection import _mint_id
from tai42_channel_web.store.questions import QuestionRecord, claim_question
from tai42_channel_web.store.registrations import SessionRegistration
from tai42_channel_web.store.settlement import restore_question
from tai42_channel_web.store.transcript import append_answered, append_settled, transcript_order

tai42_app.channels.declare_door(CHANNEL_NAME, __name__)

logger = logging.getLogger(__name__)

# A claim that lost to another end: the line and code name the end the card's badge shows.
_ALREADY_ANSWERED = "that question was already answered"
_ALREADY_ANSWERED_CODE = "already_answered"
_QUESTION_CLOSED = "that question was closed"
_QUESTION_CLOSED_CODE = "question_closed"
_QUESTION_EXPIRED = "that question expired"
_QUESTION_EXPIRED_CODE = "question_expired"
# The 400's code for a refused answer whose question was put back to be answered again.
_ANSWER_REFUSED_CODE = "answer_refused"
# The 400 answered, before any claim, once a question was put back as often as a visitor may
# re-answer it; the question itself stays until it ends or expires.
_ANSWER_RETRIES_SPENT = "that question can no longer be answered"
_ANSWER_RETRIES_SPENT_CODE = "answer_retries_spent"


class AnswerClaimError(Exception):
    """The question's own submit check failed, so the answer was not recorded (mapped to 500)."""


def _answer_from_body(raw: Any) -> tuple[Any, JSONResponse | None]:
    """The answer value carried by a parsed answer body, or ``(None, <refusal>)``.

    The body must be a JSON object carrying ``answer``, and the value
    must pass the door's transport bound (a scalar or a size-capped object). The
    claim stays authoritative on format and schema match.
    """
    if not isinstance(raw, dict) or "answer" not in raw:
        return None, _error("body must contain 'answer'", 400)
    answer = raw["answer"]
    bad_answer = _answer_refusal(answer)
    if bad_answer is not None:
        return None, _error(bad_answer, 422)
    return answer, None


async def _answering_visitor(request: Request, raw: Any) -> tuple[SessionRegistration, WebSettings] | JSONResponse:
    """The caller's session on the chat a parsed answer body names with that chat's settings, or the refusal."""
    identity = _named_identity(raw)
    if isinstance(identity, JSONResponse):
        return identity
    settings = await chat_settings(identity)
    registration = await _session(request, settings, identity)
    if isinstance(registration, JSONResponse):
        return registration
    return registration, settings


async def _claim_owned_question(
    registration: SessionRegistration, interaction_id: str, max_answer_retries: int, locale: str | None
) -> tuple[QuestionRecord, str] | JSONResponse:
    """Take the pending question's record for this caller with its callback URL, or the refusal.

    The record is READ first and refused as not-found unless the caller may answer it
    (``peek_answerable_question``). A question already put back more than
    ``max_answer_retries`` times is refused before the claim, so its record stays for the
    platform's settle. Otherwise it is claimed with ``GETDEL`` (a claim a racing duplicate or
    the question's settle already took is the same not-found).
    """
    answerable = await peek_answerable_question(registration, interaction_id)
    if answerable is None:
        return question_gone()
    if answerable.record.restores > max_answer_retries:
        replies = await chat_replies(registration.identity, registration.visitor_id, locale)
        reason = refusal_reason(replies, None, closed=True)
        return _error(_ANSWER_RETRIES_SPENT, 400, _ANSWER_RETRIES_SPENT_CODE, reason=reason)
    record = await claim_question(interaction_id)
    if record is None:
        return question_gone()
    return record, answerable.callback_url


async def _apply_claim(
    claim: AnswerClaim,
    record: QuestionRecord,
    interaction_id: str,
    answer: Any,
    answered_id: str,
    settings: WebSettings,
) -> Response:
    """Apply how the platform's claim of the answer ended.

    The record is already taken; ``settings`` are the chat's. A recorded answer appends the
    ``chat.answered`` frame under ``answered_id`` and acks; a sensitive question's frame carries
    no answer. A question another answer took, one withdrawn or closed, and one gone before its
    deadline settle the card with that end and answer a 409 naming it; one gone past its
    deadline lapses on the card's own clock, so no frame is written. The reason of a closed
    question is logged only. A refused answer and a failed submit check put the record back
    (:func:`_restore_after_lost_claim`): the first lets the visitor re-answer, told the claim's
    reason, the second raises. Every frame is appended under the write-order gate, like every
    agent-side append.
    """
    match claim.outcome:
        case AnswerClaimOutcome.ANSWERED:
            async with transcript_order(record.identity, record.address):
                await append_answered(
                    record.identity,
                    record.address,
                    interaction_id,
                    answer,
                    sensitive=record.sensitive,
                    entry_id=answered_id,
                    settings=settings,
                )
            return _ok({"status": "answered"})
        case AnswerClaimOutcome.ALREADY_ANSWERED:
            logger.info("interaction %s was already answered elsewhere; this answer was not recorded", interaction_id)
            await _settle_card(record, interaction_id, "answered", settings)
            return _error(_ALREADY_ANSWERED, 409, _ALREADY_ANSWERED_CODE)
        case AnswerClaimOutcome.WITHDRAWN | AnswerClaimOutcome.CLOSED | AnswerClaimOutcome.CALLER_ASK:
            logger.info("interaction %s takes no answer (%s): %s", interaction_id, claim.outcome, claim.reason)
            await _settle_card(record, interaction_id, "withdrawn", settings)
            return _error(_QUESTION_CLOSED, 409, _QUESTION_CLOSED_CODE)
        case AnswerClaimOutcome.GONE:
            if datetime.now(UTC) >= record.timeout_at:
                logger.info("interaction %s is gone at or past its deadline; the question expired", interaction_id)
                return _error(_QUESTION_EXPIRED, 409, _QUESTION_EXPIRED_CODE)
            logger.info("interaction %s is gone before its deadline; the question was withdrawn", interaction_id)
            await _settle_card(record, interaction_id, "withdrawn", settings)
            return _error(_QUESTION_CLOSED, 409, _QUESTION_CLOSED_CODE)
        case AnswerClaimOutcome.REFUSED:
            return await _answer_refused(claim.reason, record, interaction_id, settings)
        case AnswerClaimOutcome.HANDLER_FAILED:
            failure = f"submit check failed: {claim.reason}"
            lost = await _restore_after_lost_claim(interaction_id, record, failure, settings)
            if lost is not None:
                return lost
            raise AnswerClaimError(f"interaction {interaction_id}'s answer was not recorded: {failure}")


async def _answer_refused(
    reason: str | None, record: QuestionRecord, interaction_id: str, settings: WebSettings
) -> Response:
    """Put the record back and tell the visitor the claim's ``reason``, so they can answer again."""
    if reason is None:
        raise RuntimeError("a refused claim carries no reason")
    lost = await _restore_after_lost_claim(interaction_id, record, f"refused: {reason}", settings)
    if lost is not None:
        return lost
    return _error(reason, 400, _ANSWER_REFUSED_CODE, reason=reason)


async def _restore_after_lost_claim(
    interaction_id: str, record: QuestionRecord, failure: str, settings: WebSettings
) -> Response | None:
    """Put the claimed ``record`` back after a claim that did not land; the reply where it is not back to answer.

    ``None`` where it is back: the caller's own reply follows and carries ``failure`` itself. Otherwise the reply
    names the state the card shows — expired past the deadline, or the end the platform's settle left, with which
    the restore settled the card — and the claim's own ``failure``, which that reply does not carry, is logged
    here, as it is where the restore itself fails, whose error then answers the visitor.
    """
    try:
        outcome = await restore_question(interaction_id, record, settings)
    except Exception:
        logger.warning(
            "the claim of interaction %s's answer did not land (%s) and putting its question back failed; "
            "the visitor gets the store's error, which is raised",
            interaction_id,
            failure,
        )
        raise
    if outcome == "restored":
        return None
    if outcome == "lapsed":
        logger.warning(
            "the claim of interaction %s's answer did not land (%s) and the question's deadline passed during it; "
            "the visitor is told it expired",
            interaction_id,
            failure,
        )
        return _error(_QUESTION_EXPIRED, 409, _QUESTION_EXPIRED_CODE)
    logger.warning(
        "the claim of interaction %s's answer did not land (%s) and the question ended during it (%s); "
        "its card was settled as the record was put back",
        interaction_id,
        failure,
        outcome,
    )
    if outcome == "answered":
        return _error(_ALREADY_ANSWERED, 409, _ALREADY_ANSWERED_CODE)
    return _error(_QUESTION_CLOSED, 409, _QUESTION_CLOSED_CODE)


async def _settle_card(record: QuestionRecord, interaction_id: str, end: str, settings: WebSettings) -> None:
    """Append the ``chat.settled`` frame of a question this answer lost, under the pair's write-order gate."""
    async with transcript_order(record.identity, record.address):
        await append_settled(record.identity, record.address, interaction_id, end, settings)


@tai42_app.http.custom_route(
    "/questions/{interaction_id}/answer",
    door=CHANNEL_DOOR_NAME,
    methods=["POST"],
    summary="Answer a pending web chat question",
    tags=["channels"],
    response_model=AnswerResultResponse,
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=True,
        error_statuses=(400, 401, 403, 404, 409, 413, 422, 500, 501),
        success_status=200,
        rate_limit_family=CHAT_RATE_LIMIT_FAMILY,
        rate_limit_budget=CHAT_RATE_LIMIT_BUDGET,
    ),
)
async def web_answer(request: Request) -> Response:
    """Claim a pending web question with the visitor's answer.

    The record is READ first and answered only when its conversation — BOTH the web
    route identity and the address — is the caller's own; a question is answerable
    solely from the conversation it was asked in, and a foreign one is reported as not
    found. Only then is it taken with ``GETDEL`` and the platform claims the interaction
    in-process, whose outcome drives the status policy (see ``_apply_claim``). A claim that
    raises puts the record back so the visitor's retry still resolves it, then re-raises —
    unless the question's deadline passed during the claim (409 ``question_expired``) or the
    platform's end landed during it, which the restore meets and settles the card with,
    answered as that end. A lost claim's own failure is logged where the reply does not
    carry it, the restore's own failure included.

    A visitor may re-answer a question whose answer did not land only ``max_answer_retries``
    times, checked before the claim, since each may run the question's own submit check. The
    record is never dropped before its deadline, so every end still reaches the card.
    """
    refusal = _visitor_refusal(request)
    if refusal is not None:
        return refusal
    interaction_id = request.path_params["interaction_id"]

    raw, refusal = await _json_body(request, web_settings())
    if refusal is not None:
        return refusal
    answer, refusal = _answer_from_body(raw)
    if refusal is not None:
        return refusal
    visitor = await _answering_visitor(request, raw)
    if isinstance(visitor, JSONResponse):
        return visitor
    registration, settings = visitor
    # The session's captured link params ride the answer as enrichment beside it, the
    # SAME params a MESSAGE turn from this session carries — re-bounded by the shared
    # entry-param validator so an over-count/over-size set is a clean 422 rather than
    # an opaque claim error. No reply_id is invented here: on web an option tap
    # flows through the message door, so the answer body is the raw scalar/object plus
    # these params only.
    try:
        params = bound_entry_params(registration.params, mode=OverBoundParamsMode.REFUSE, door=CHANNEL_DOOR_NAME)
    except ValueError as exc:
        return _error(str(exc), 422)

    locale = accept_language_locale(request.headers)
    claimed = await _claim_owned_question(registration, interaction_id, settings.max_answer_retries, locale)
    if isinstance(claimed, JSONResponse):
        return claimed
    record, callback_url = claimed
    # The claimed record is NOT restored on a refusal: a stored callback outside the platform's
    # prefix is poisoned, and the raise answers 500 with nothing claimed.
    pin_stored_callback(callback_url, interaction_id=interaction_id, what="answer")

    # The answer's medium id is the id its chat.answered entry is appended under, minted
    # before the claim so the platform records the same id the transcript shows.
    answered_id = _mint_id()
    try:
        claim = await tai42_app.channels.claim_answer(
            callback_url,
            answer,
            medium_message_id=answered_id,
            params=params or None,
            locale=locale,
        )
    except Exception as exc:
        lost = await _restore_after_lost_claim(interaction_id, record, repr(exc), settings)
        if lost is not None:
            return lost
        raise
    return await _apply_claim(claim, record, interaction_id, answer, answered_id, settings)
