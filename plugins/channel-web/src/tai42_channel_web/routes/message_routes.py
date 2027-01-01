"""The inbound-message doors: send one visitor message, submit one ask-less form, and react to one message.

The first two bridge a participant message into the conversation through the shared bridge; the
third hands the visitor's emoji to the platform's reaction door.
"""

from __future__ import annotations

import hashlib
from typing import Any
from uuid import uuid4

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import DeclaredRouteMetadata, tai42_app
from tai42_contract.channels import MessageReactionIn
from tai42_contract.conversations import (
    BlankInboundTextError,
    ReactionRateLimitedError,
    ThreadQueueOverflowError,
    validate_bounded_object,
)
from tai42_contract.interactions import (
    IngestedMedia,
    MediaNotFoundError,
    MediaOrigin,
)
from tai42_contract.locale import accept_language_locale
from tai42_kit.conversations.entry_params import OverBoundParamsMode, bound_entry_params
from tai42_kit.conversations.inbound_media import build_inbound_media_params, inbound_media_placeholder
from tai42_kit.interactions import entered_form
from tai42_kit.model_refusals import refusals_text

from tai42_channel_web.channel import _media_frame_item
from tai42_channel_web.channel_door import CHANNEL_DOOR_NAME, CHANNEL_NAME
from tai42_channel_web.chat_settings import chat_settings
from tai42_channel_web.routes.door_body import door_body
from tai42_channel_web.routes.dtos import (
    FormSubmissionBody,
    MessageAcceptedResponse,
    MessageBody,
    MessageReactedResponse,
    MessageReactionBody,
)
from tai42_channel_web.routes.envelope import _error, _ok
from tai42_channel_web.routes.limits import CHAT_RATE_LIMIT_BUDGET, CHAT_RATE_LIMIT_FAMILY
from tai42_channel_web.routes.session_access import (
    _client_bucket,
    _serves,
    _session,
)
from tai42_channel_web.settings import WebSettings
from tai42_channel_web.store.forms import read_form_record
from tai42_channel_web.store.registrations import SessionRegistration
from tai42_channel_web.store.transcript import append_message, append_message_reaction, transcript_order

tai42_app.channels.declare_door(CHANNEL_NAME, __name__)

# ONE wording for a form token that is unknown, expired, or another conversation's:
# no response may differ by which, or the refusal becomes a token/ownership oracle.
_FORM_NOT_FOUND = "form not found (unknown, expired, or already gone)"


def _provider_message_id(identity: str, address: str, client_message_id: str | None) -> str:
    """The bridge's dedup id for one message POST.

    Without a retry key every POST mints a fresh id, so every POST is its own turn.
    With one, the id is derived from the key AND the whole conversation the message
    goes into — ``(identity, address)``, which is what a conversation is keyed by
    everywhere else. A re-POST of a reply the browser never saw resolves to the turn
    the first attempt already started; a message the same visitor sends to a
    DIFFERENT web route is a different conversation and must never be deduped against
    it (the bridge dedups identity-blind, so it would answer the first route's turn id
    and the text would land on the first route's transcript). No visitor can reach
    into another's dedup space either: neither half is the caller's to choose — the
    address comes from their registration, and both halves are ``:``-free, so the
    join is unambiguous.
    """
    if client_message_id is None:
        return uuid4().hex
    return hashlib.sha256(f"{identity}:{address}:{client_message_id}".encode()).hexdigest()


def _turn_params(registration: SessionRegistration, reply_id: str | None) -> dict[str, str] | None:
    """The turn's opaque enrichment params.

    The session's captured link params, plus a tapped reply option's ``id`` under
    ``reply_id`` when one rode this send. ``None`` when neither is present, so a plain
    typed message's payload stays byte-identical to before.

    The merged dict is re-bounded by the shared entry-param validator here (rather than only
    inside ``accept``, which would surface an over-count/over-size merge as an opaque 500):
    the caller maps a ``ValueError`` to a 422 the visitor's chip tap can be refused with.
    """
    params = dict(registration.params)
    if reply_id is not None:
        params["reply_id"] = reply_id
    return bound_entry_params(params, mode=OverBoundParamsMode.REFUSE, door=CHANNEL_DOOR_NAME)


async def _bind_attachments(
    address: str, pmid: str, attachment_ids: list[str]
) -> tuple[list[IngestedMedia], Response | None]:
    """Bind each referenced media id to the owning message BEFORE ``accept`` sees the items.

    Every id binds to the one ``pmid`` under the visitor's ownership key, so an accepted
    turn never references unbound media and a retry re-binds idempotently; a media a
    record already holds stays that record's, the message holding its id. Returns the
    bound items, or a loud typed refusal on the first bind that fails: an unknown /
    expired / not-owned id → 400 ``media_unbindable``.

    A bind is never undone. Items bound before a later id's refusal (400), the
    merged-param 422, or an ``accept`` fault stay bound to ``pmid`` until the media record
    ages out at its retention horizon; a retry with the same ``client_message_id`` derives
    the same ``pmid`` and re-binds those items idempotently rather than duplicating them.
    So a 400/422 return is a refusal of the message, never a rollback of the binds.
    """
    origin = MediaOrigin(channel_id="web", participant_identity=address, message_id=pmid)
    bound: list[IngestedMedia] = []
    for media_id in attachment_ids:
        try:
            bound.append(await tai42_app.media.bind_media(media_id, origin=origin))
        except MediaNotFoundError:
            return bound, _error("attachment is no longer available", 400, "media_unbindable")
    return bound, None


def _turn_text_and_params_for_media(
    bound: list[IngestedMedia], text: str, params: dict[str, str] | None
) -> tuple[str, dict[str, str] | None, Response | None]:
    """The turn text and params for a message carrying attachments.

    The turn text is the media placeholder when the visitor sent no caption (``accept``
    refuses blank text); the first attachment's identity rides the parity ``media_*``
    params merged into any existing params and re-bounded together. Returns a 422 refusal
    when the merged params exceed the entry-param bound.
    """
    first = bound[0]
    turn_text = text if text.strip() else inbound_media_placeholder(first.item.kind.value, filename=first.item.filename)
    media_params = build_inbound_media_params(
        door=CHANNEL_DOOR_NAME,
        kind=first.item.kind.value,
        media_id=first.media_id,
        mime_type=first.mime,
        filename=first.item.filename,
        size=first.size,
        sha256=first.sha256,
    )
    try:
        merged = bound_entry_params(
            {**(params or {}), **media_params}, mode=OverBoundParamsMode.REFUSE, door=CHANNEL_DOOR_NAME
        )
    except ValueError as exc:
        return text, params, _error(str(exc), 422)
    return turn_text, merged, None


async def _bridge_inbound_message(
    request: Request,
    settings: WebSettings,
    identity: str,
    address: str,
    cap_key: str,
    text: str,
    client_message_id: str | None,
    params: dict[str, str] | None,
    blank_message: str,
    *,
    reply_to_medium_message_id: str | None,
    attachment_ids: list[str] | None = None,
    form: dict[str, Any] | None = None,
    form_tag: str | None = None,
) -> Response:
    """Bridge one participant message into its web conversation and append the visitor's own frame.

    The visitor's frame is appended under the accept-returned id; both the accept and the
    append are held under the conversation's write-order gate.

    Shared by the messages door and the form-submission door. The inbound transcript
    entry is appended only once ``accept`` has RETURNED a turn id (a refused message
    never pollutes the transcript; a shed one has an id and is appended exactly as the
    bridge recorded it), and it reuses that ``message_id`` so a retry re-appends under
    the SAME id and the page's id-keyed replay still shows one message. The gate spans
    ``accept`` and the append so a shed message's slow-down reply cannot land ahead of
    the message that caused it.

    ``settings`` are the chat's. ``reply_to_medium_message_id`` is the id of the message this one
    quotes, handed to ``accept`` as is.

    ``attachment_ids`` are the served-media ids the message references (the messages
    door only — the form door carries no attachments). The provider message id is
    computed ONCE and every id is bound to it BEFORE ``accept`` sees the items, because
    ``accept`` consumes the bound ``attachments`` as an input and an accepted turn must
    never reference unbound media; a retry re-derives the same id, so the bind is
    idempotent for the same message. When the visitor sent no caption the turn text
    handed to ``accept`` is the media placeholder (``accept`` refuses blank text), while
    the visitor's OWN frame keeps the raw ``text`` — a caption-less send renders a
    media-only bubble. The first attachment's identity rides the parity ``media_*``
    params alongside the typed ``attachments``.
    """
    async with transcript_order(identity, address):
        pmid = _provider_message_id(identity, address, client_message_id)
        bound: list[IngestedMedia] = []
        turn_text = text
        if attachment_ids:
            bound, bind_refusal = await _bind_attachments(address, pmid, attachment_ids)
            if bind_refusal is not None:
                return bind_refusal
            turn_text, params, params_refusal = _turn_text_and_params_for_media(bound, text, params)
            if params_refusal is not None:
                return params_refusal
        try:
            message_id = await tai42_app.conversations.accept(
                channel="web",
                our_identity=identity,
                client_address=address,
                cap_key=cap_key,
                text=turn_text,
                provider_message_id=pmid,
                # The web door's own id for this message: the medium has no other.
                medium_message_id=pmid,
                reply_to_medium_message_id=reply_to_medium_message_id,
                params=params,
                attachments=[item.item for item in bound] or None,
                locale=accept_language_locale(request.headers),
                form=form,
                form_tag=form_tag,
            )
        except BlankInboundTextError:
            return _error(blank_message, 400)
        except LookupError as exc:
            return _error(str(exc), 404)
        except ThreadQueueOverflowError as exc:
            # A full per-thread FIFO is retriable. The channel accept path sheds rate limits
            # silently (no exception), so there is no 429 to map here.
            return _error(str(exc), 503)
        await append_message(
            identity,
            address,
            "in",
            text,
            entry_id=message_id,
            client_message_id=client_message_id,
            medium_message_id=pmid,
            media=[_media_frame_item(item.item) for item in bound] or None,
            settings=settings,
        )
    return _ok({"message_id": message_id, "visitor_id": address})


@tai42_app.http.custom_route(
    "/messages",
    door=CHANNEL_DOOR_NAME,
    methods=["POST"],
    summary="Send a web chat message into the visitor's conversation",
    tags=["channels"],
    response_model=MessageAcceptedResponse,
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=True,
        error_statuses=(400, 401, 403, 404, 413, 422, 501, 503),
        success_status=200,
        rate_limit_family=CHAT_RATE_LIMIT_FAMILY,
        rate_limit_budget=CHAT_RATE_LIMIT_BUDGET,
    ),
)
async def web_messages(request: Request) -> Response:
    """Bridge one visitor message into their own web conversation.

    The conversation ``client_address`` is the registered visitor id — never taken
    from the body — and the body's ``identity`` must be the one the session was minted
    on: a session bought on one web route buys nothing on another, and the refusal is
    the one a caller with no session at all gets. The ``provider_message_id`` is
    minted fresh per POST unless the body carries a ``client_message_id``, in which
    case it is derived from that key and the caller's address so a retried POST
    resolves to the first attempt's turn.
    """
    body = await door_body(request, MessageBody)
    if isinstance(body, Response):
        return body
    settings = await chat_settings(body.identity)
    # The per-message attachment COUNT is the chat's setting, enforced here before any
    # bind (the pure wire layer bounds only each id's shape); an over-count list is the
    # same 422 body refusal as a malformed one.
    if body.attachment_ids is not None and len(body.attachment_ids) > settings.max_attachments_per_message:
        return _error(
            f"invalid request body: attachment_ids must reference at most "
            f"{settings.max_attachments_per_message} attachments",
            422,
        )
    registration = await _session(request, settings, body.identity)
    if isinstance(registration, JSONResponse):
        return registration
    address = registration.visitor_id
    # The captured link params plus a tapped reply option's id (params.reply_id) ride the
    # turn; an over-count/over-size merge is a clean 422 rather than an opaque accept 500.
    try:
        params = _turn_params(registration, body.reply_id)
    except ValueError as exc:
        return _error(str(exc), 422)
    # The conversation identity is the minted visitor id, which a visitor can rotate at
    # will — so it cannot bound spend. The turn cap keys instead on the accountable
    # NETWORK bucket, the same value the public-route rate limiter derives.
    cap_key = _client_bucket(request)
    return await _bridge_inbound_message(
        request,
        settings,
        body.identity,
        address,
        cap_key,
        body.text,
        body.client_message_id,
        params,
        "message text is blank",
        # The widget has no reply action: a message quotes no earlier one.
        reply_to_medium_message_id=None,
        attachment_ids=body.attachment_ids,
    )


@tai42_app.http.custom_route(
    "/forms/{token}",
    door=CHANNEL_DOOR_NAME,
    methods=["POST"],
    summary="Submit an ask-less web form into the visitor's conversation",
    tags=["channels"],
    response_model=MessageAcceptedResponse,
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=True,
        error_statuses=(400, 401, 403, 404, 413, 422, 501, 503),
        success_status=200,
        rate_limit_family=CHAT_RATE_LIMIT_FAMILY,
        rate_limit_budget=CHAT_RATE_LIMIT_BUDGET,
    ),
)
async def web_form_submit(request: Request) -> Response:
    """Bridge one ask-less form submission as a participant message.

    The token names a ``chat.form`` card's stored record. The record must exist AND
    its conversation — both the web route identity and the address — must be the
    caller's own session's: a foreign, expired, and never-minted token all answer
    the ONE uniform 404, so the refusal is never a token or ownership oracle. The
    record is READ, never claimed — a form is submittable again and again, each
    submission its own participant message (the option-chips precedent).

    The values pass the same transport bound the answer door's form branch applies
    (a JSON object of finite numbers, size-capped) and are NEVER validated against
    the stored schema: participant-shaped data the platform re-bounds (size/depth) at
    ``accept`` and no consumer may trust as schema-conformant. The text every
    consumer sees is rendered HERE from the STORED schema's labels — the client
    contributes values only.
    """
    body = await door_body(request, FormSubmissionBody)
    if isinstance(body, Response):
        return body
    try:
        validate_bounded_object(body.values, what="values")
    except ValueError as exc:
        return _error(str(exc), 422)
    settings = await chat_settings(body.identity)
    registration = await _session(request, settings, body.identity)
    if isinstance(registration, JSONResponse):
        return registration

    record = await read_form_record(request.path_params["token"])
    if record is None or not _serves(registration, record.identity) or record.address != registration.visitor_id:
        return _error(_FORM_NOT_FOUND, 404)
    address = registration.visitor_id
    # The same accountable cap key as the messages door: the network bucket, never
    # the resettable visitor id.
    cap_key = _client_bucket(request)
    entered = entered_form(body.values, record.schema, record.time_zone)
    return await _bridge_inbound_message(
        request,
        settings,
        record.identity,
        address,
        cap_key,
        entered.text,
        body.client_message_id,
        registration.params or None,
        "form values render to a blank message",
        # A form submission answers its form; it names no earlier message.
        reply_to_medium_message_id=None,
        form=entered.form,
        # The caller-set opaque per-send tag rides the SERVER-side record, never the client
        # body — a client-supplied form_tag is not a FormSubmissionBody field and is ignored.
        form_tag=record.form_tag,
    )


@tai42_app.http.custom_route(
    "/messages/{message_id}/reaction",
    door=CHANNEL_DOOR_NAME,
    methods=["POST"],
    summary="Put the visitor's emoji on a web chat message, or take it off",
    tags=["channels"],
    response_model=MessageReactedResponse,
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=True,
        error_statuses=(400, 401, 403, 404, 413, 422, 501, 503),
        success_status=200,
        rate_limit_family=CHAT_RATE_LIMIT_FAMILY,
        rate_limit_budget=CHAT_RATE_LIMIT_BUDGET,
    ),
)
async def web_message_reaction(request: Request) -> Response:
    """Hand one visitor emoji on a message of their own conversation to the platform, and show it on their page.

    ``message_id`` is the medium message id of the message. The session and the accountable
    network bucket are the messages door's. Every POST is a reaction of its own, under an
    ``event_id`` minted here. The visitor's own frame is appended only once
    ``accept_reaction`` returned, so a refused reaction never shows; both are held under the
    conversation's write-order gate, so an answer to the reaction cannot land ahead of it.
    The answer names the conversation the reaction entered, so a page whose stream is on another
    follows it there.
    """
    body = await door_body(request, MessageReactionBody)
    if isinstance(body, Response):
        return body
    settings = await chat_settings(body.identity)
    registration = await _session(request, settings, body.identity)
    if isinstance(registration, JSONResponse):
        return registration
    address = registration.visitor_id
    message_id = request.path_params["message_id"]
    try:
        reaction = MessageReactionIn(
            event_id=uuid4().hex,
            emoji=body.emoji,
            removed=body.removed,
            participant=address,
            medium_message_id=message_id,
        )
    except ValidationError as exc:
        return _error(refusals_text(MessageReactionIn, exc), 422)
    async with transcript_order(body.identity, address):
        try:
            await tai42_app.conversations.accept_reaction(
                "web", body.identity, address, _client_bucket(request), reaction
            )
        except LookupError as exc:
            return _error(str(exc), 404)
        except (ReactionRateLimitedError, ThreadQueueOverflowError) as exc:
            return _error(str(exc), 503)
        await append_message_reaction(
            body.identity, address, message_id, "in", body.emoji, removed=body.removed, settings=settings
        )
    return _ok({"reacted": True, "visitor_id": address})
