"""The reaction door: run a pending form question's mid-form reaction, in-process.

A SIBLING of the answer door for a reacting form. It runs the SAME session + cross-origin
+ question-record checks the answer door runs, then hands the event and the values filled so
far to the platform. The ticket lives only inside the stored ``callback_url`` and never
reaches the browser; the visitor sees only the returned form update. The reaction is
STATELESS: the record is READ (never claimed), so the question stays open.
"""

from __future__ import annotations

import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import DeclaredRouteMetadata, tai42_app
from tai42_contract.channels import ReactionClaim
from tai42_contract.locale import accept_language_locale

from tai42_channel_web.channel_door import CHANNEL_DOOR_NAME, CHANNEL_NAME
from tai42_channel_web.routes.callback_pin import pin_stored_callback
from tai42_channel_web.routes.dtos import ReactionResultResponse, _reaction_refusal
from tai42_channel_web.routes.envelope import _error, _json_body, _ok
from tai42_channel_web.routes.limits import CHAT_RATE_LIMIT_BUDGET, CHAT_RATE_LIMIT_FAMILY
from tai42_channel_web.routes.question_access import peek_answerable_question, question_gone
from tai42_channel_web.routes.session_access import (
    _named_session,
    _visitor_refusal,
)
from tai42_channel_web.settings import web_settings

tai42_app.channels.declare_door(CHANNEL_NAME, __name__)

logger = logging.getLogger(__name__)


def _reaction_from_body(raw: Any) -> tuple[Any, Any, JSONResponse | None]:
    """The ``(event, values)`` carried by a parsed reaction body, or ``(None, None, <refusal>)``.

    The body must be a JSON object carrying BOTH ``event`` and ``values``, and both must
    pass the door's transport bound. The reaction stays authoritative on the
    event's declared triggers and on the values' schema fit.
    """
    if not isinstance(raw, dict) or "event" not in raw or "values" not in raw:
        return None, None, _error("body must contain 'event' and 'values'", 400)
    event = raw["event"]
    values = raw["values"]
    bad = _reaction_refusal(event, values)
    if bad is not None:
        return None, None, _error(bad, 422)
    return event, values, None


@tai42_app.http.custom_route(
    "/questions/{interaction_id}/react",
    door=CHANNEL_DOOR_NAME,
    methods=["POST"],
    summary="React to a pending web chat form question",
    tags=["channels"],
    response_model=ReactionResultResponse,
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=True,
        error_statuses=(400, 401, 403, 404, 413, 422, 500, 501),
        success_status=200,
        rate_limit_family=CHAT_RATE_LIMIT_FAMILY,
        rate_limit_budget=CHAT_RATE_LIMIT_BUDGET,
    ),
)
async def web_react(request: Request) -> Response:
    """Run a mid-form reaction of a pending web form question.

    A SIBLING of the answer door: the record is reactable only from the conversation it was
    asked in — BOTH the web route identity and the address the caller's own — so a foreign
    one is reported as not found, under the SAME session + cross-origin + ownership checks
    the answer door applies. The record is PEEKED, never claimed: a reaction records nothing
    and leaves the question open. The validated form update is returned to the visitor. A
    question that is no longer an open reacting form answers the question doors' one
    not-found (which end it met, this door does not tell: the card's frame or clock names
    it), a refused reaction a 400 with the platform's reason, and one whose handler failed a 500
    with the whole sentence the person is told.
    """
    refusal = _visitor_refusal(request)
    if refusal is not None:
        return refusal
    settings = web_settings()
    interaction_id = request.path_params["interaction_id"]

    raw, refusal = await _json_body(request, settings)
    if refusal is not None:
        return refusal
    event, values, refusal = _reaction_from_body(raw)
    if refusal is not None:
        return refusal
    registration = await _named_session(request, settings, raw)
    if isinstance(registration, JSONResponse):
        return registration

    # The record is READ, never claimed: a reaction leaves the question open.
    answerable = await peek_answerable_question(registration, interaction_id)
    if answerable is None:
        return question_gone()
    pin_stored_callback(answerable.callback_url, interaction_id=interaction_id, what="reaction")

    reaction = await tai42_app.channels.react(
        answerable.callback_url, event, values, locale=accept_language_locale(request.headers)
    )
    return _reaction_reply(reaction, interaction_id)


def _reaction_reply(reaction: ReactionClaim, interaction_id: str) -> Response:
    """What the visitor is told of how ``reaction`` ended."""
    if reaction.update is not None:
        return _ok(reaction.update)
    if reaction.gone:
        logger.info("the reaction found interaction %s no longer open", interaction_id)
        return question_gone()
    if reaction.failed is not None:
        # A whole sentence, so it goes with no ``reason`` for the widget to put into its own.
        return _error(reaction.failed, 500)
    reason = reaction.refused
    if reason is None:
        raise RuntimeError("the reaction ended with no update, no refusal, no failure and its question still open")
    return _error(reason, 400, reason=reason)
