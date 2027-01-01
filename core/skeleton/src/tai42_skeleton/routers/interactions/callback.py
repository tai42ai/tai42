"""The unauthenticated external-answer callback routes (GET page + POST claim) for the interactions surface.

Serves ``/api/interactions/callback/{ticket}`` (its mid-form reaction sibling is
:mod:`.callback_react`).
The callback ticket is a bearer capability minted by the ``ask`` helper; it is
never deleted, and a duplicate callback resolves idempotently to 200. The door is NOT audience-gated —
the ticket IS the authorization (an external-answer flow deliberately addresses
outsiders); the ticket is delivered ONLY over the configured channel, so no stream or
read frame ever carries it. The door takes no platform sign-in: a credential a request
presents is never verified as one, so the secret that locks a question may ride any header,
``Authorization`` included.
"""

from __future__ import annotations

import logging
import sys
from typing import Any, Literal, NamedTuple, assert_never

from pydantic import BaseModel, ValidationError
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from tai42_contract.channels import AnswerClaim, AnswerClaimOutcome
from tai42_contract.hooks import TopicVerifierBinding
from tai42_contract.interactions import (
    CALLBACK_LINK_FORMATS,
    AnswerFormat,
    InteractionState,
    Wording,
)
from tai42_contract.locale import accept_language_locale
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.conversations.entry_params import OverBoundParamsMode, bound_entry_params

from tai42_skeleton.app.http import http_surface
from tai42_skeleton.app.route_registry import DeclaredRouteMetadata
from tai42_skeleton.conversations.drawn_replies import question_replies, request_replies
from tai42_skeleton.interactions.callback_claim import claim_typed_answer, resolve_claim
from tai42_skeleton.interactions.caller_ask import is_caller_ask
from tai42_skeleton.interactions.continuation_frame import CONTINUATION_DOOR
from tai42_skeleton.interactions.expiry import expired_refusal
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.middleware.rate_limit import SKELETON_ROUTE_BUDGET
from tai42_skeleton.operations.adapter import parse_json_object
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.webhooks.verify import VERIFY_ERROR, WebhookVerifyFailure, verify_webhook

from .callback_envelope import callback_json, callback_post
from .form_controls import FormRenderError
from .form_render import _render_form_page
from .pages import (
    _BASE_HEADERS,
    _FORM_HTML_HEADERS,
    _HTML_HEADERS,
    _render_awaiting_page,
    _render_confirm_page,
    _render_done_page,
)

logger = logging.getLogger(__name__)

# This submodule's OWN package object, captured at import time from ``sys.modules`` — NOT
# ``from tai42_skeleton.routers import interactions``, whose parent-attribute read is stale
# mid-reload. The seam symbols (``client_ctx``/``interactions_settings``/
# ``interactions_store_configured``) are read through it at call time.
_pkg = sys.modules["tai42_skeleton.routers.interactions"]

# A ``post_only`` (body-signature) verifier authenticates the raw body only, so an
# empty-body POST carries no signed answer — the query string is unauthenticated
# and must never supply the answer. The deny is a constant, request-independent
# message: the answer must ride the signed body.
_POST_ONLY_EMPTY_BODY_DENY = "verified callback requires a signed request body"


def _callback_gone(settings: InteractionsSettings) -> Response:
    """The 404 every GET answers when it will not serve a page.

    Whether the ticket is unknown, expired, pruned, or bound to a verifier-only question —
    answered or still live — must not be distinguishable from outside, or a ticket holder
    would have a silent state oracle on a capability URL. So the body is ONE constant: the
    deployment's ``INTERACTIONS_CALLBACK_GONE_TEXT``.
    """
    return PlainTextResponse(settings.callback_gone_text, status_code=404, headers=_BASE_HEADERS)


def _callback_fault(settings: InteractionsSettings, interaction_id: str, case: str) -> Response:
    """The loud 500 a GET answers when a stored record cannot be drawn.

    A record that bypassed the ask door's checks is a server bug: the reason is logged with
    the interaction id and the case, and the end user reads the deployment's
    ``INTERACTIONS_CALLBACK_FAULT_TEXT`` as plain text — never the record's own words, which
    ride the broken record, and never the generic JSON error envelope.
    """
    logger.exception("form callback GET: %s for interaction %s", case, interaction_id)
    return PlainTextResponse(settings.callback_fault_text, status_code=500, headers=_BASE_HEADERS)


def _params_to_answer(request: Request) -> dict:
    """The query params as the delivered answer, never silent last-wins.

    A single occurrence yields the scalar string (``?a=1`` -> ``{"a": "1"}``), a
    repeated key yields a list (``?tag=a&tag=b`` -> ``{"tag": ["a", "b"]}``).
    """
    result: dict[str, Any] = {}
    for key, value in request.query_params.multi_items():
        if key in result:
            existing = result[key]
            if isinstance(existing, list):
                existing.append(value)
            else:
                result[key] = [existing, value]
        else:
            result[key] = value
    return result


def _verifier_bound(state: InteractionState) -> bool:
    """Whether the external question carries a verifier binding at all.

    Presence of the ``verifier`` key is the only test: a present value that does not validate is
    bound (and refused by :func:`_verify_callback`), never read as an unbound ticket-only question.
    """
    return "verifier" in (state.request.format_payload or {})


async def _verify_callback(request: Request, raw: bytes, state: InteractionState) -> tuple[Response | None, bool]:
    """Run the question's bound verifier over the raw callback body.

    Return ``(deny_response, False)`` on any failure (nothing recorded, ticket
    unconsumed), or ``(None, post_only)`` when the question is unbound or verification
    passes — ``post_only`` tells the caller whether the verifier signs only the body
    (True for a body-signature verifier), so an empty-body POST must not draw its answer
    from the unauthenticated query string.

    The unbound question returns ``(None, False)`` so its ticket-only query-param
    path stays open; only a passing body-signature verifier returns
    ``(None, True)``.

    Fails CLOSED (:func:`verify_webhook`): a signature failure -> 401 (constant message); an
    unknown verifier name / missing secret env / verifier bug -> 500. A stored binding that is
    not a :class:`TopicVerifierBinding` is a 500 too, so a binding of another shape can never
    open an unverified door.
    """
    if not _verifier_bound(state):
        return None, False
    interaction_id = state.request.interaction_id
    try:
        binding = TopicVerifierBinding.model_validate((state.request.format_payload or {})["verifier"])
    except ValidationError:
        binding = None
    if binding is None:
        logger.error("callback verify: malformed verifier binding for interaction %s", interaction_id)
        return callback_json({"error": VERIFY_ERROR}, 500), False
    try:
        verdict = await verify_webhook(
            binding,
            raw,
            request.headers,
            method=request.method,
            subject=f"interaction {interaction_id}",
            with_replay_defense=False,
        )
    except WebhookVerifyFailure as exc:
        return callback_json({"error": exc.message}, exc.status), False
    return None, verdict.post_only


class _TypedAnswer(NamedTuple):
    """The answer a POST carries, and what was sent beside it."""

    answer: Any
    params: dict[str, str] | None
    medium_message_id: str | None
    reply_to_medium_message_id: str | None


def _parse_typed_answer(raw: bytes, fmt: AnswerFormat) -> Response | _TypedAnswer:
    """Parse a typed answer body into a :class:`_TypedAnswer`, or a 400.

    A malformed body yields the 400. An empty body is an affirmative confirm tap
    (CONFIRM) or a required-answer 400 (text/select); a JSON object supplies ``answer``,
    OPTIONAL ``params`` (opaque enrichment validated against the shared transport
    bounds), OPTIONAL ``medium_message_id`` (a string: the id the medium gave the
    reply) and OPTIONAL ``reply_to_medium_message_id`` (a non-blank string: the medium's id of
    the message the reply quoted). Query params never carry the answer here.
    """
    if not raw:
        if fmt is AnswerFormat.CONFIRM:
            # The GET-confirm page's form POSTs an empty body — an affirmative tap.
            return _TypedAnswer(True, None, None, None)
        # text/select: an answer is required.
        return callback_json({"error": "body must contain 'answer'"}, 400)
    try:
        parsed = parse_json_object(raw)
    except BadRequestError as exc:
        return callback_json({"error": exc.message}, 400)
    if "answer" not in parsed:
        return callback_json({"error": "body must contain 'answer'"}, 400)
    answer_params: dict[str, str] | None = None
    if "params" in parsed:
        raw_params = parsed["params"]
        if not isinstance(raw_params, dict):
            return callback_json({"error": "params must be a JSON object"}, 400)
        try:
            answer_params = bound_entry_params(raw_params, mode=OverBoundParamsMode.REFUSE, door=CONTINUATION_DOOR.name)
        except ValueError as exc:
            return callback_json({"error": f"invalid params: {exc}"}, 400)
    medium_message_id = parsed.get("medium_message_id")
    if medium_message_id is not None and not isinstance(medium_message_id, str):
        return callback_json({"error": "medium_message_id must be a string"}, 400)
    reply_to_medium_message_id = parsed.get("reply_to_medium_message_id")
    if reply_to_medium_message_id is not None and (
        not isinstance(reply_to_medium_message_id, str) or not reply_to_medium_message_id.strip()
    ):
        return callback_json({"error": "reply_to_medium_message_id must be a non-blank string"}, 400)
    return _TypedAnswer(parsed["answer"], answer_params, medium_message_id, reply_to_medium_message_id)


def _external_answer(request: Request, raw: bytes, *, post_only: bool) -> Response | _TypedAnswer:
    """An external question's answer: the JSON-object body verbatim, else the query params of an empty body.

    A body wins: the query params beside one are the provider's routing metadata, ignored. A
    body-signature verifier (``post_only``) signs only the raw body, so a replayed signature over an
    empty body must never let ``?approved=true`` inject an answer.
    """
    if not raw:
        if post_only:
            return callback_json({"error": _POST_ONLY_EMPTY_BODY_DENY}, 400)
        return _TypedAnswer(_params_to_answer(request), None, None, None)
    try:
        return _TypedAnswer(parse_json_object(raw), None, None, None)
    except BadRequestError as exc:
        return callback_json({"error": exc.message}, 400)


def _claim_reply(interaction_id: str, claim: AnswerClaim, *, external: bool) -> JSONResponse:
    """The door's reply to a claim's outcome.

    A refusal of a typed answer also names the failing ``field`` or the submit check's
    ``errors``, and ``retry_in_place``: whether the person may answer the same question again.
    """
    match claim.outcome:
        case AnswerClaimOutcome.ANSWERED:
            return callback_json({"data": {"interaction_id": interaction_id, "status": "answered"}}, 200)
        case AnswerClaimOutcome.ALREADY_ANSWERED:
            return callback_json({"data": {"status": "already_answered"}}, 200)
        case AnswerClaimOutcome.GONE:
            return callback_json({"error": "not found"}, 404)
        case AnswerClaimOutcome.WITHDRAWN | AnswerClaimOutcome.CLOSED | AnswerClaimOutcome.CALLER_ASK:
            return callback_json({"error": claim.reason}, 409)
        case AnswerClaimOutcome.HANDLER_FAILED:
            return callback_json({"error": claim.reason}, 502)
        case AnswerClaimOutcome.REFUSED:
            body: dict[str, Any] = {"error": claim.reason}
            if not external:
                body["retry_in_place"] = claim.retry_in_place
                located = {"field": claim.field, "errors": claim.errors}
                body.update({key: value for key, value in located.items() if value is not None})
            return callback_json(body, 400)
        case _:
            assert_never(claim.outcome)


async def _callback_post(request: Request, raw: bytes) -> Response:
    """The answer claim over ``raw``, the body bytes the caller's size guard already read."""
    ticket = request.path_params["ticket"]
    resolved = await resolve_claim(ticket)
    if resolved is None:
        # Uniform 404: same status and body whether the ticket never existed or
        # expired — no timing or body distinction.
        return callback_json({"error": "not found"}, 404)
    interaction_id, state = resolved
    external = state is not None and state.request.answer_format is AnswerFormat.EXTERNAL
    answer = _TypedAnswer(None, None, None, None)
    if state is not None and not is_caller_ask(state):
        # A bound door authenticates before it reports anything about the ticket's state, so a
        # caller without the secret cannot tell a live bound question from an answered one. A
        # failure consumes nothing: a legitimate retry still works.
        denied, post_only = await _verify_callback(request, raw, state)
        if denied is not None:
            return denied
        if state.status == "pending":
            # The body is read for a live question only: a late retry is told how the question ended.
            parsed = (
                _external_answer(request, raw, post_only=post_only)
                if external
                else _parse_typed_answer(raw, state.request.answer_format)
            )
            if isinstance(parsed, Response):
                return parsed
            answer = parsed
    claim = await claim_typed_answer(
        interaction_id,
        state,
        answer.answer,
        ticket=ticket,
        params=answer.params,
        medium_message_id=answer.medium_message_id,
        reply_to_medium_message_id=answer.reply_to_medium_message_id,
        replies=question_replies(interaction_id, state, inbound_locale=accept_language_locale(request.headers)),
    )
    return _claim_reply(interaction_id, claim, external=external)


def _page_wording(state: InteractionState) -> Wording | None:
    # The parked ask's per-send ``wording`` catalogue off the stored ``format_payload``, parsed into
    # the model once so each page draws the caller's heading/sentence/button. Reading the record
    # already validated it against ``Wording`` (a record that fails is answered by
    # :func:`_callback_fault` before any page is chosen).
    raw = (state.request.format_payload or {}).get("wording")
    return Wording.model_validate(raw) if raw is not None else None


async def _callback_get(request: Request, r: Any, store: InteractionStore, settings: InteractionsSettings) -> Response:
    ticket = request.path_params["ticket"]
    interaction_id = await store.resolve_ticket(r, ticket)
    if interaction_id is None:
        return _callback_gone(settings)
    try:
        state = await store.get_state(r, interaction_id)
    except ValidationError:
        # A stored record that fails its model (its ``wording`` among it) cannot be drawn.
        return _callback_fault(settings, interaction_id, "stored record fails its model")
    if state is None:
        # State pruned while the ticket lives out its TTL tail — plain 404, never
        # a confirm page for a dead interaction.
        return _callback_gone(settings)
    if _verifier_bound(state):
        # A verifier-bound question is server-to-server ONLY: the browser confirm
        # form posts an EMPTY body (answer in query params) and can never carry a
        # provider signature, so no page is ever served here — not a confirm page
        # while the question is live, and not a done page after it is answered.
        # Both states answer the same constant 404 every other non-page branch
        # sends: a caller must not learn from the response whether the ticket is
        # live, answered, or dead. The ticket for a bound question is never
        # exported to a human, so no legitimate reader loses anything.
        return _callback_gone(settings)
    if expired_refusal(interaction_id, state) is not None:
        # An expired question takes no answer: the same page as a question that is gone.
        return _callback_gone(settings)
    replies = request_replies(state.request, inbound_locale=accept_language_locale(request.headers))
    if state.status == "answered":
        return HTMLResponse(_render_done_page(_page_wording(state), await replies.texts()), headers=_HTML_HEADERS)
    if state.request.answer_format is AnswerFormat.FORM:
        # A channel-delivered form needs a real answer surface: render its schema
        # server-side. An unrenderable schema on a form record is a server bug —
        # answer a loud 500 with a logged reason, never a blank/half-rendered page.
        try:
            page = _render_form_page(state.request.format_payload, await replies.texts())
        except FormRenderError:
            return _callback_fault(settings, interaction_id, "unrenderable schema")
        return HTMLResponse(page, headers=_FORM_HTML_HEADERS)
    if state.request.answer_format in CALLBACK_LINK_FORMATS:
        # Only these formats map the confirm form's empty-body POST to an
        # answer (confirm -> True, external -> the query-param payload). The page reads the caller's
        # ``wording.answer_page.confirm`` copy and ``wording.answer.confirm`` button when set.
        return HTMLResponse(_render_confirm_page(_page_wording(state)), headers=_HTML_HEADERS)
    # A ticketed text/select question needs a VALUE answer, which no bare confirm
    # tap gives, so no page with an action that would be rejected.
    return HTMLResponse(_render_awaiting_page(_page_wording(state)), headers=_HTML_HEADERS)


class InteractionCallbackAck(BaseModel):
    """The POST callback door's JSON body.

    ``answered`` (with the ``interaction_id`` just recorded) or the idempotent
    ``already_answered`` (no id — someone else's answer already landed). The GET method
    of this route serves an HTML page, not this body.
    """

    interaction_id: str | None = None
    status: Literal["answered", "already_answered"]


@http_surface().custom_route(
    "/api/interactions/callback/{ticket}",
    door=CONTINUATION_DOOR.name,
    methods=["GET", "POST"],
    summary="External interaction callback door",
    tags=["interactions"],
    response_model=InteractionCallbackAck,
    success_media_types={"GET": ("text/html",)},
    authed=False,
    pre_auth=True,
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=False,
        error_statuses=(400, 401, 404, 409, 413, 500, 502),
        success_status=200,
        rate_limit_budget=SKELETON_ROUTE_BUDGET,
    ),
)
async def callback(request: Request) -> Response:
    """Serve the external interaction callback door (GET page, POST answer claim)."""
    # Rate limiting for this public route lives in the app-level
    # ``RateLimitMiddleware``, registered at app construction so it is always on
    # (tunable/disable via ``TAI_RATE_LIMIT_*``); it runs ahead of this route for
    # the interactions-callback rate-limit family.
    settings = _pkg.interactions_settings()
    # The router serves HEAD wherever it serves GET; the server drops its body.
    if request.method not in ("GET", "HEAD"):
        return await callback_post(request, settings, _callback_post)
    # This route is UNAUTHENTICATED, so an unconfigured store answers the page's own uniform 404,
    # never a discriminable 501 that would tell an outsider the store is absent.
    if not _pkg.interactions_store_configured():
        return _callback_gone(settings)
    async with _pkg.client_ctx(RedisClient, settings.redis) as r:
        return await _callback_get(request, r, InteractionStore(settings.key_prefix), settings)
