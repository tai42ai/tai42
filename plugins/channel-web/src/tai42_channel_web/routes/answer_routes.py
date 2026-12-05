"""The answer door: forward a pending question's answer to its interactions callback.

Applies the callback's reply as the status policy.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import DeclaredRouteMetadata, tai42_app
from tai42_kit.clients.impl.http import HttpxClient
from tai42_kit.conversations.entry_params import OverBoundParamsMode, bound_entry_params

from tai42_channel_web.channel_door import CHANNEL_DOOR_NAME, CHANNEL_NAME
from tai42_channel_web.routes.callback_pin import pin_stored_callback
from tai42_channel_web.routes.dtos import AnswerResultResponse, _answer_refusal
from tai42_channel_web.routes.envelope import _error, _json_body, _ok
from tai42_channel_web.routes.limits import CHAT_RATE_LIMIT_BUDGET, CHAT_RATE_LIMIT_FAMILY
from tai42_channel_web.routes.question_access import peek_forwardable_question, question_gone
from tai42_channel_web.routes.session_access import (
    _CROSS_ORIGIN,
    _CROSS_ORIGIN_CODE,
    _SESSION_MISSING,
    _SESSION_MISSING_CODE,
    _session,
    _store_off,
)
from tai42_channel_web.session import is_cross_origin
from tai42_channel_web.settings import web_settings
from tai42_channel_web.store.connection import _mint_id
from tai42_channel_web.store.questions import QuestionRecord, claim_question
from tai42_channel_web.store.registrations import SessionRegistration
from tai42_channel_web.store.settlement import QuestionRestore, restore_question
from tai42_channel_web.store.transcript import append_answered, append_settled, transcript_order

tai42_app.channels.declare_door(CHANNEL_NAME, __name__)

logger = logging.getLogger(__name__)

# A forward that lost to another end: the line and code name the end the card's badge shows.
_ALREADY_ANSWERED = "that question was already answered"
_ALREADY_ANSWERED_CODE = "already_answered"
_QUESTION_CLOSED = "that question was closed"
_QUESTION_CLOSED_CODE = "question_closed"
_QUESTION_EXPIRED = "that question expired"
_QUESTION_EXPIRED_CODE = "question_expired"
# The line answered when the callback door refused an answer without an error message of
# its own — never the raw body an intermediary may have written.
_CALLBACK_REFUSED = "the answer was refused"
# The 400's code for a refused answer whose question was put back to be answered again.
_ANSWER_REFUSED_CODE = "answer_refused"
# The 400 answered, before any forward, once a question's forwards were put back as often as a
# visitor may re-answer — each refused, failed or lost in transport; the question itself stays
# until it ends or expires.
_ANSWER_RETRIES_SPENT = "that question can no longer be answered"
_ANSWER_RETRIES_SPENT_CODE = "answer_retries_spent"


class AnswerForwardError(Exception):
    """The interactions callback door did not accept the forwarded answer (mapped to 500)."""


def _door_error_detail(response: httpx.Response) -> str | None:
    """The callback door's OWN error message, or ``None`` when the reply does not carry one.

    Only a body in this platform's envelope is relayed. Anything else — a proxy or WAF
    page that answered instead of the door, a framework traceback, an upstream banner
    — is replaced and logged: it is written by an intermediary, names hosts and
    software the visitor is not entitled to, and this is an anonymous public route.
    """
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("error"), str):
        return payload["error"][:500]
    logger.warning(
        "the interactions callback door answered HTTP %d with a body that is not this platform's error "
        "envelope; the visitor is told nothing of it: %s",
        response.status_code,
        response.text[:500],
    )
    return None


def _is_already_answered(response: httpx.Response) -> bool:
    """``True`` for the callback door's idempotent lost-claim reply.

    ``200 {"data": {"status": "already_answered"}}`` — the door's ONLY answer to a lost claim; it has no 409.
    """
    try:
        payload = response.json()
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    data = payload.get("data")
    return isinstance(data, dict) and data.get("status") == "already_answered"


async def _forward_answer(
    callback_url: str, answer: Any, medium_message_id: str, params: dict[str, str] | None = None
) -> httpx.Response:
    """POST the answer to the interaction's callback door and return its response.

    Sends ``{"answer": <value>, "medium_message_id": <id>}`` plus ``"params"`` when the session
    carried link enrichment; the caller applies the status policy. Mirrors the skeleton seam's
    body shape, so a web answer delivers the same enrichment beside its answer that a MESSAGE
    turn does. ``medium_message_id`` is the id of the ``chat.answered`` entry this answer is
    appended under once the door accepts it.
    """
    body: dict[str, Any] = {"answer": answer, "medium_message_id": medium_message_id}
    if params:
        body["params"] = params
    async with tai42_app.clients.client_ctx(HttpxClient, timeout=web_settings().http_timeout_seconds) as client:
        return await client.post(callback_url, json=body)


def _answer_from_body(raw: Any) -> tuple[Any, JSONResponse | None]:
    """The forwardable answer value carried by a parsed answer body, or ``(None, <refusal>)``.

    The body must be a JSON object carrying ``answer``, and the value
    must pass the door's transport bound (a scalar or a size-capped object). The
    callback door stays authoritative on format and schema match.
    """
    if not isinstance(raw, dict) or "answer" not in raw:
        return None, _error("body must contain 'answer'", 400)
    answer = raw["answer"]
    bad_answer = _answer_refusal(answer)
    if bad_answer is not None:
        return None, _error(bad_answer, 422)
    return answer, None


async def _claim_owned_question(
    registration: SessionRegistration, interaction_id: str, max_answer_retries: int
) -> tuple[QuestionRecord, str] | JSONResponse:
    """Claim the pending question for this caller with its forward target, or the refusal.

    The record is READ first and refused as not-found unless the caller may forward to it
    (``peek_forwardable_question``). A question whose forwards were already put back more than
    ``max_answer_retries`` times is refused before the claim, so its record stays for the
    platform's settle. Otherwise it is claimed with ``GETDEL`` (a claim a racing duplicate or
    the question's settle already took is the same not-found).
    """
    forwardable = await peek_forwardable_question(registration, interaction_id)
    if forwardable is None:
        return question_gone()
    if forwardable.record.restores > max_answer_retries:
        return _error(_ANSWER_RETRIES_SPENT, 400, _ANSWER_RETRIES_SPENT_CODE)
    record = await claim_question(interaction_id)
    if record is None:
        return question_gone()
    return record, forwardable.callback_url


async def _apply_forward_result(
    forwarded: httpx.Response,
    record: QuestionRecord,
    interaction_id: str,
    answer: Any,
    answered_id: str,
) -> Response:
    """Apply the callback door's reply to a forwarded answer.

    The record is already claimed. A 2xx carrying ``already_answered`` recorded someone else's
    answer: no ``chat.answered`` frame, a ``chat.settled`` frame ``answered`` and a 409 coded
    ``already_answered``. Any other 2xx appends the ``chat.answered`` frame under ``answered_id``
    and acks; a sensitive question's frame carries no answer. A 409 is the door's refusal of a
    withdrawn question: a ``chat.settled`` frame ``withdrawn``, the record not restored, and a 409
    coded ``question_closed`` with this plugin's own line, the door's detail logged only. A 404 is
    terminal (the ticket is gone): before the record's deadline the question was withdrawn, so a
    ``chat.settled`` frame ``withdrawn`` and a 409 coded ``question_closed``; at or past it the card
    lapses on its own clock, no frame is written, and the 409 is coded ``question_expired``. Every
    frame is appended under the write-order gate, like every agent-side append. A 400 rejected THIS
    answer and anything else failed the forward: the record is put back before its deadline (past
    it, a 409 coded ``question_expired``), and where the platform's end landed during the forward
    the restore meets it and settles the card with it, answered as that end
    (:func:`_lost_forward_reply`). Otherwise a 400 lets the
    visitor re-answer (code ``answer_refused``), its ``error`` the door's OWN error, else the fixed
    refusal, and its ``reason`` the door's own error when it gave one; anything else raises so the
    visitor can retry.
    """
    if forwarded.status_code // 100 == 2:
        if _is_already_answered(forwarded):
            logger.info("interaction %s was already answered elsewhere; this forward recorded nothing", interaction_id)
            await _settle_card(record, interaction_id, "answered")
            return _error(_ALREADY_ANSWERED, 409, _ALREADY_ANSWERED_CODE)
        async with transcript_order(record.identity, record.address):
            await append_answered(
                record.identity,
                record.address,
                interaction_id,
                answer,
                sensitive=record.sensitive,
                entry_id=answered_id,
            )
        return _ok({"status": "answered"})
    if forwarded.status_code == 409:
        logger.info(
            "interaction %s was withdrawn before this forward; the answer was refused: %s",
            interaction_id,
            _door_error_detail(forwarded),
        )
        await _settle_card(record, interaction_id, "withdrawn")
        return _error(_QUESTION_CLOSED, 409, _QUESTION_CLOSED_CODE)
    if forwarded.status_code == 404:
        if datetime.now(UTC) < record.timeout_at:
            logger.info(
                "callback door returned terminal HTTP 404 for %s before its deadline; the question was withdrawn",
                interaction_id,
            )
            await _settle_card(record, interaction_id, "withdrawn")
            return _error(_QUESTION_CLOSED, 409, _QUESTION_CLOSED_CODE)
        logger.info(
            "callback door returned terminal HTTP 404 for %s at or past its deadline; the question expired",
            interaction_id,
        )
        return _error(_QUESTION_EXPIRED, 409, _QUESTION_EXPIRED_CODE)
    if forwarded.status_code == 400:
        reason = _door_error_detail(forwarded)
        lost = _lost_forward_reply(
            await restore_question(interaction_id, record),
            interaction_id,
            f"HTTP 400: {reason or '(no error of its own)'}",
        )
        if lost is not None:
            return lost
        return _error(reason or _CALLBACK_REFUSED, 400, _ANSWER_REFUSED_CODE, reason=reason)
    failure = f"HTTP {forwarded.status_code}: {forwarded.text[:500]}"
    lost = _lost_forward_reply(await restore_question(interaction_id, record), interaction_id, failure)
    if lost is not None:
        return lost
    raise AnswerForwardError(f"interactions callback rejected the answer: {failure}")


def _lost_forward_reply(outcome: QuestionRestore, interaction_id: str, failure: str) -> Response | None:
    """The reply to a failed or refused forward whose restore did not put the question back to be answered again.

    ``None`` where it did: the caller's own reply follows and carries ``failure`` itself. Otherwise the reply names
    the state the card shows — expired past the deadline, or the end the platform's settle left, with which the
    restore settled the card — and the forward's own ``failure``, which that reply does not carry, is logged here.
    """
    if outcome == "restored":
        return None
    if outcome == "lapsed":
        logger.warning(
            "the forward of interaction %s's answer did not land (%s) and the question's deadline passed during it; "
            "the visitor is told it expired",
            interaction_id,
            failure,
        )
        return _error(_QUESTION_EXPIRED, 409, _QUESTION_EXPIRED_CODE)
    logger.warning(
        "the forward of interaction %s's answer did not land (%s) and the question ended during it (%s); "
        "its card was settled as the record was put back",
        interaction_id,
        failure,
        outcome,
    )
    if outcome == "answered":
        return _error(_ALREADY_ANSWERED, 409, _ALREADY_ANSWERED_CODE)
    return _error(_QUESTION_CLOSED, 409, _QUESTION_CLOSED_CODE)


async def _settle_card(record: QuestionRecord, interaction_id: str, end: str) -> None:
    """Append the ``chat.settled`` frame of a question this forward lost, under the pair's write-order gate."""
    async with transcript_order(record.identity, record.address):
        await append_settled(record.identity, record.address, interaction_id, end)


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
    """Forward an answer to a pending web question's interactions callback.

    The record is READ first and answered only when its conversation — BOTH the web
    route identity and the address — is the caller's own; a question is answerable
    solely from the conversation it was asked in, and a foreign one is reported as not
    found. Only then is it claimed with ``GETDEL``. The callback door's reply drives
    the status policy (see ``_apply_forward_result``); a transport failure puts the
    record back so the visitor's retry still resolves it, then re-raises — unless the
    question's deadline passed during the forward (409 ``question_expired``) or the
    platform's end landed during it, which the restore meets and settles the card with,
    answered as that end. A lost forward's own failure is logged where the reply does not
    carry it.

    A visitor may re-answer a question whose forward did not land only ``max_answer_retries``
    times, checked before the claim: a forward spends a slot of the interactions callback door's own rate
    limit, which is keyed on this server's egress IP and shared with every other channel's
    answer forwards, so an unbounded re-answer loop here drains a bucket the whole
    deployment rides. The record is never dropped before its deadline, so every end still
    reaches the card.
    """
    if is_cross_origin(request):
        return _error(_CROSS_ORIGIN, 403, _CROSS_ORIGIN_CODE)
    off = _store_off()
    if off is not None:
        return off
    settings = web_settings()
    registration = await _session(request, settings)
    if registration is None:
        return _error(_SESSION_MISSING, 401, _SESSION_MISSING_CODE)
    interaction_id = request.path_params["interaction_id"]

    raw, refusal = await _json_body(request, settings)
    if refusal is not None:
        return refusal
    answer, refusal = _answer_from_body(raw)
    if refusal is not None:
        return refusal
    # The session's captured link params ride the answer as enrichment beside it, the
    # SAME params a MESSAGE turn from this session carries — re-bounded by the shared
    # entry-param validator so an over-count/over-size set is a clean 422 rather than
    # an opaque callback error. No reply_id is invented here: on web an option tap
    # flows through the message door, so the answer body is the raw scalar/object plus
    # these params only.
    try:
        params = bound_entry_params(registration.params, mode=OverBoundParamsMode.REFUSE, door=CHANNEL_DOOR_NAME)
    except ValueError as exc:
        return _error(str(exc), 422)

    claimed = await _claim_owned_question(registration, interaction_id, settings.max_answer_retries)
    if isinstance(claimed, JSONResponse):
        return claimed
    record, callback_url = claimed
    # The claimed record is NOT restored on a refusal: a stored callback outside the platform's
    # prefix is poisoned, and the raise answers 500 with nothing sent.
    pin_stored_callback(callback_url, interaction_id=interaction_id, forwarded="answer")

    # The answer's medium id is the id its chat.answered entry is appended under, minted
    # before the forward so the callback door records the same id the transcript shows.
    answered_id = _mint_id()
    try:
        forwarded = await _forward_answer(callback_url, answer, answered_id, params)
    except httpx.HTTPError as exc:
        # Transport failure — restore so the visitor's retry still resolves it.
        lost = _lost_forward_reply(
            await restore_question(interaction_id, record), interaction_id, f"transport failure: {exc!r}"
        )
        if lost is not None:
            return lost
        raise
    return await _apply_forward_result(forwarded, record, interaction_id, answer, answered_id)
