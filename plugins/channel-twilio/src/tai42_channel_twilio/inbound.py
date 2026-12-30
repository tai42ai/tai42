"""Inbound Twilio webhook — where the human's reply enters the system.

``POST /api/channels/twilio/inbound`` is unauthenticated (Twilio cannot send the
platform api key); auth is the ``X-Twilio-Signature`` HMAC under the auth token of the
connection the request names — a message by its ``To``, a status by its path — validated
fail-closed. Until it validates, a message's ``To`` serves that lookup and nothing else in the
body is read. Two correctness rules:

* The signed URL must be the EXACT public URL Twilio called, reconstructed from
  ``X-Forwarded-Proto``/``X-Forwarded-Host`` behind a TLS-terminating proxy. A
  spoofed header only changes the URL the HMAC is computed over, so it can only
  make validation FAIL — forging a PASS still needs the auth token.
* The signed params must be the RAW form pairs including duplicates
  (``parse_qsl`` over the raw body); collapsing to a dict drops duplicate keys
  and breaks the signature.

Twilio's scheme carries no timestamp, so the ``MessageSid`` claim is the replay
guard. A reply matching a pending question answers it with its ``Body``, outer
whitespace stripped; on a correlation miss the message enters the conversation bridge
instead. A message with no body and no media is never an answer: it gets one
unsupported-type notice.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from urllib.parse import parse_qsl

from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.channels import InboundAnswerOutcome, InboundBridge
from tai42_contract.conversations import (
    DeliveryReceipt,
    InboundMediaKind,
    InboundRejectionReason,
)
from tai42_contract.interactions import (
    MediaOrigin,
)
from tai42_kit.conversations.entry_params import OverBoundParamsMode, bound_entry_params
from tai42_kit.conversations.inbound_claim import DeliveryInFlightError
from tai42_kit.conversations.inbound_media import build_inbound_media_params, inbound_media_placeholder
from tai42_kit.net import open_media_stream
from tai42_kit.net.media_faults import (
    MEDIA_FETCH_AND_INGEST_FAULTS,
    inbound_media_kind_for_mime,
    media_fault_is_transient,
    media_rejection_reason,
)
from tai42_kit.net.request_body import RequestBodyTooLargeError, read_bounded_body

from tai42_channel_twilio.channel_door import CHANNEL_DOOR_NAME, CHANNEL_NAME, STATUS_PATH
from tai42_channel_twilio.connection import TwilioAccount, receiving_account
from tai42_channel_twilio.correlation import (
    WHATSAPP_ADDRESS_PREFIX,
    claim_delivery,
    correlation_key,
    mark_reply_window,
    settle_delivery,
    twilio_correlation_store,
)

tai42_app.channels.declare_door(CHANNEL_NAME, __name__)

logger = logging.getLogger(__name__)

_SIGNATURE_HEADER = "X-Twilio-Signature"
# Twilio's mandated request-signature digest is HMAC-SHA1; 20 bytes, 28 base64 chars.
_SHA1_DIGEST_LEN = hashlib.sha1().digest_size  # noqa: S324
# Bound what an unauthenticated route reads into memory — loud 413, never truncation.
_MAX_BODY_BYTES = 1 * 1024 * 1024

# Twilio MessageStatus → the terminal receipt to record; anything else (queued,
# sent, sending, ...) is a non-terminal no-op.
_DELIVERY_RECEIPTS = {
    "failed": DeliveryReceipt.FAILED,
    "undelivered": DeliveryReceipt.FAILED,
    "delivered": DeliveryReceipt.DELIVERED,
    "read": DeliveryReceipt.DELIVERED,
}


class SignatureRejectedError(Exception):
    """The request failed Twilio signature authentication (mapped to 401)."""


def _reconstruct_public_url(request: Request) -> str:
    """The exact public URL Twilio called, as seen from outside the proxy.

    Scheme/host from ``X-Forwarded-Proto``/``X-Forwarded-Host`` when the trusted
    proxy set them (first value of a list), else the request's own; the path, percent-encoded
    as it was sent, and the raw query from the request unchanged.
    """
    proto_header = request.headers.get("x-forwarded-proto")
    proto = proto_header.split(",")[0].strip() if proto_header else request.url.scheme
    host_header = request.headers.get("x-forwarded-host") or request.headers.get("host")
    if not host_header:
        raise SignatureRejectedError("request carries no Host header — cannot reconstruct the signed URL")
    host = host_header.split(",")[0].strip()
    url = f"{proto}://{host}{request.scope['raw_path'].decode('ascii')}"
    if request.url.query:
        url = f"{url}?{request.url.query}"
    return url


def _validate_signature(
    auth_token: str, public_url: str, form_pairs: list[tuple[str, str]], provided: str | None
) -> None:
    """Validate ``X-Twilio-Signature`` or raise ``SignatureRejectedError``.

    Twilio's algorithm: append each POST param's name+value (params sorted by
    name, no delimiters) to the full URL, HMAC-SHA1 with the auth token, base64.
    Compared constant-time over the decoded digest bytes.
    """
    if provided is None:
        raise SignatureRejectedError(f"missing {_SIGNATURE_HEADER} header")
    payload = public_url + "".join(name + value for name, value in sorted(form_pairs))
    expected = hmac.new(auth_token.encode("utf-8"), payload.encode("utf-8"), hashlib.sha1).digest()
    try:
        provided_digest = base64.b64decode(provided, validate=True)
    except ValueError as exc:
        raise SignatureRejectedError(f"{_SIGNATURE_HEADER} is not valid base64") from exc
    if len(provided_digest) != _SHA1_DIGEST_LEN:
        raise SignatureRejectedError(f"{_SIGNATURE_HEADER} is not a SHA-1 digest")
    if not hmac.compare_digest(provided_digest, expected):
        raise SignatureRejectedError(f"{_SIGNATURE_HEADER} mismatch")


async def _read_form_pairs(request: Request) -> list[tuple[str, str]]:
    """The request's RAW form pairs (duplicates kept), read under the body bound and not authenticated yet.

    Raises ``RequestBodyTooLargeError`` (→ 413) or ``SignatureRejectedError`` (→ 401).
    """
    raw = await read_bounded_body(request, _MAX_BODY_BYTES)
    try:
        body_text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        # Twilio signs UTF-8 bodies; undecodable bytes can't carry a valid signature.
        raise SignatureRejectedError("body is not valid UTF-8") from exc
    return parse_qsl(body_text, keep_blank_values=True)


async def _authenticated_account(
    request: Request, form_pairs: list[tuple[str, str]], number: str | None
) -> TwilioAccount:
    """The account of ``number``, once the request's signature validates with that account's auth token.

    Raises ``SignatureRejectedError`` (→ 401) where the request names no number, no connection of the
    number is served, or the signature does not match.
    """
    if not number:
        raise SignatureRejectedError("the request names no receiving number")
    account = await receiving_account(number)
    if account is None:
        raise SignatureRejectedError("no connection is served for the number the request names")
    _validate_signature(
        account.auth_token.get_secret_value(),
        _reconstruct_public_url(request),
        form_pairs,
        request.headers.get(_SIGNATURE_HEADER),
    )
    return account


def _auth_error_response(exc: RequestBodyTooLargeError | SignatureRejectedError, route: str) -> Response:
    """The response to a request that was not authenticated: 413 for an oversized body, else 401."""
    if isinstance(exc, RequestBodyTooLargeError):
        return PlainTextResponse("payload too large", status_code=413)
    logger.warning("rejected Twilio %s: %s", route, exc)
    return PlainTextResponse("signature verification failed", status_code=401)


@tai42_app.http.custom_route(
    "/inbound",
    door=CHANNEL_DOOR_NAME,
    methods=["POST"],
    summary="Twilio inbound message webhook",
    tags=["channels"],
    response_model=None,
    no_body_reason="Twilio inbound webhook: 204/plain-text, no JSON body",
)
async def twilio_inbound(request: Request) -> Response:
    """Receive a Twilio inbound message and resolve the pair's pending question, or route it to the bridge.

    Order is load-bearing: bounded body read (413) → the connection of the message's ``To`` →
    the signature under that connection's token (401) → the ``MessageSid`` claim → the WhatsApp
    reply-window mark → the blank check → the media check → the shared inbound-answer ladder. A sid
    already handled acks 204; a sid another delivery is handling now answers 503, so Twilio retries
    it (under the ``#rp=5xx`` override) once that delivery has finished. A message with no body and
    no media is content this channel cannot read and never an answer: it skips the ladder (a pending
    question stays parked), gets one unsupported-type notice and acks 204. A message
    that carries media is never an answer either: it skips the ladder (a pending question stays
    parked) and bridges as one turn per media item, its caption riding the first. A text-only
    correlated reply is resolved by the ladder (answer / retry-in-place / bridge over the
    plugin's :class:`CorrelationStore`); a correlation MISS (``NO_CORRELATION``)
    goes to this channel's bridge. Every resolved/kept/bridged outcome acks 204 and marks the
    ``MessageSid`` handled; an ``AnswerForwardError`` (the question's submit check failed) or a store
    fault propagates and releases the claim, so Twilio's retry re-runs the ladder — the answer is
    never silently lost.
    """
    try:
        form_pairs = await _read_form_pairs(request)
        # The signature is over the raw pairs, duplicates included; every read is of the single values.
        form = dict(form_pairs)
        account = await _authenticated_account(request, form_pairs, form.get("To"))
    except (RequestBodyTooLargeError, SignatureRejectedError) as exc:
        return _auth_error_response(exc, "inbound")

    message_sid = form.get("MessageSid")
    if not message_sid:
        return PlainTextResponse("missing MessageSid", status_code=400)

    try:
        claim = await claim_delivery(message_sid)
    except DeliveryInFlightError:
        logger.info("Twilio inbound %s is being handled by another delivery; answered 503", message_sid)
        return PlainTextResponse("delivery in flight", status_code=503)
    if claim is None:
        return Response(status_code=204)
    async with settle_delivery(claim):
        return await _handle_inbound(form, message_sid, account)


async def _handle_inbound(form: dict[str, str], message_sid: str, account: TwilioAccount) -> Response:
    """Route one claimed inbound: the reply-window mark, then the blank, media or ladder path."""
    # Inbound direction: To = the deployment's Twilio number, From = the human.
    twilio_number = form.get("To", "")
    human_number = form.get("From", "")

    # Every WhatsApp message from the human — a correlated answer or media included — opens the
    # 24-hour reply window from the sid's first receipt, so it advances before the ladder decides
    # what the message is, and a retry after a raised ladder opens it from the same instant.
    if human_number.startswith(WHATSAPP_ADDRESS_PREFIX):
        await mark_reply_window(twilio_number, human_number, message_sid)
    if _is_blank_inbound(form):
        return await _reject_blank_inbound(form, message_sid)
    quoted_sid = _replied_message_sid(form)
    if _media_count(form) > 0:
        return await _bridge_inbound(form, message_sid, account, reply_to_medium_message_id=quoted_sid)
    result = await tai42_app.channels.handle_inbound_answer(
        channel_id="twilio",
        correlation_key=correlation_key(twilio_number, human_number),
        # A typed SMS answers with its Body minus outer whitespace.
        answer=form.get("Body", "").strip(),
        store=twilio_correlation_store,
        bridge=InboundBridge(
            channel_id="twilio",
            our_identity=twilio_number,
            client_address=human_number,
            # The provider attests the From number, so it is both the conversation
            # identity and the party the turn cap holds accountable.
            cap_key=human_number,
            provider_message_id=message_sid,
            # The MessageSid is also the id a later quote of this message names.
            medium_message_id=message_sid,
            reply_to_medium_message_id=quoted_sid,
            # A bridged (gone-ask / hard-mismatch) reply carries the Body verbatim.
            bridge_text=form.get("Body", ""),
        ),
    )
    if result.outcome is InboundAnswerOutcome.NO_CORRELATION:
        # No pending question (unrelated text or expired) — route to the bridge.
        return await _bridge_inbound(form, message_sid, account, reply_to_medium_message_id=quoted_sid)
    # FORWARDED / RETRY_KEPT / BRIDGED: the ladder resolved (or already bridged) the reply.
    return Response(status_code=204)


def _replied_message_sid(form: dict[str, str]) -> str | None:
    """The ``MessageSid`` of the message this one replies to, or ``None``.

    Twilio sends ``OriginalRepliedMessageSid`` only on WhatsApp, for a reply to a message from
    the last 7 days; an SMS never carries it. An absent or blank value quotes nothing.
    """
    sid = form.get("OriginalRepliedMessageSid")
    return sid if sid is not None and sid.strip() else None


def _media_count(form: dict[str, str]) -> int:
    """The number of MMS media items the inbound carries (``NumMedia``; absent → 0).

    A present-but-non-integer value is a Twilio protocol violation and raises loudly
    (propagated as a 5xx so the malformed delivery is never silently treated as media-less).
    """
    raw = form.get("NumMedia")
    if raw is None:
        return 0
    return int(raw)


async def _bridge_inbound(
    form: dict[str, str], message_sid: str, account: TwilioAccount, *, reply_to_medium_message_id: str | None
) -> Response:
    """Route an uncorrelated text message, or any message that carries media, into the conversation bridge.

    ``our_identity`` = To, ``client_address`` = From (verbatim). A text-only message
    bridges one turn under the bare ``MessageSid``; an MMS fetches and ingests each
    media item, bridging ONE served turn per item (``provider_message_id=f"{sid}-{N}"``)
    with the typed attachment and the parity ``media_*`` params — the ``Body`` caption
    rides the first item, a caption-less item a sanitised ``[kind]`` placeholder so the
    turn is never blank. Every turn carries ``reply_to_medium_message_id``, the sid of the
    message this one replies to (``None`` when it replies to none). A permanent media failure
    notifies the participant once and acks; a transient fetch/read fault propagates so Twilio
    redelivers. A message with no route bound is logged and success-acked (the provider must
    not retry-storm a permanently-unrouted message);
    a retryable overflow, a message refused while the server reloads, or an infrastructure
    failure propagates as a 5xx so Twilio redelivers when its webhook URL carries the
    ``#rp=5xx`` override, rather than silently dropping it.
    """
    try:
        await _accept_inbound(form, message_sid, account, reply_to_medium_message_id=reply_to_medium_message_id)
    except LookupError as exc:
        logger.warning("unrouted Twilio inbound %s dropped: %s", message_sid, exc)
    return Response(status_code=204)


def _is_blank_inbound(form: dict[str, str]) -> bool:
    """Whether the inbound carries no body and no media — content this channel cannot read, never an answer."""
    return not form.get("Body", "").strip() and _media_count(form) <= 0


async def _reject_blank_inbound(form: dict[str, str], message_sid: str) -> Response:
    """Answer a blank inbound with one unsupported-type notice and success-ack it.

    A pending question to the user is left parked, so their next message still answers it.
    """
    logger.warning("blank Twilio inbound %s not bridged; sending the unsupported notice", message_sid)
    await tai42_app.conversations.notify_inbound_rejected(
        channel_id="twilio",
        recipient=form.get("From", ""),
        sender_identity=form.get("To", ""),
        kind=_blank_inbound_kind(form),
        reason=InboundRejectionReason.UNSUPPORTED_TYPE,
    )
    return Response(status_code=204)


def _blank_inbound_kind(form: dict[str, str]) -> str:
    """The content label of an inbound with no body and no media: ``location`` when it shares one."""
    return "location" if "Latitude" in form else "empty"


async def _accept_inbound(
    form: dict[str, str], message_sid: str, account: TwilioAccount, *, reply_to_medium_message_id: str | None
) -> None:
    """Accept the inbound as one text turn, or one served turn per MMS media item.

    The provider attests the From number, so it is both the conversation identity and
    the party the turn cap holds accountable. Each MMS media item is fetched from Twilio
    and ingested into the platform's served store; a transient fetch/read fault RAISES so
    Twilio redelivers (the ``MessageSid`` claim is released), a permanent one notifies the
    participant once and acks.
    """
    our_identity = form.get("To", "")
    client_address = form.get("From", "")
    media_count = _media_count(form)
    if media_count <= 0:
        await tai42_app.conversations.accept(
            channel="twilio",
            our_identity=our_identity,
            client_address=client_address,
            cap_key=client_address,
            text=form.get("Body", ""),
            provider_message_id=message_sid,
            medium_message_id=message_sid,
            reply_to_medium_message_id=reply_to_medium_message_id,
        )
        return

    body = form.get("Body", "")
    has_caption = bool(body.strip())
    for index in range(media_count):
        caption = body if index == 0 and has_caption else None
        await _accept_media_item(
            form=form,
            message_sid=message_sid,
            index=index,
            our_identity=our_identity,
            client_address=client_address,
            account=account,
            caption=caption,
            reply_to_medium_message_id=reply_to_medium_message_id,
        )


async def _accept_media_item(
    *,
    form: dict[str, str],
    message_sid: str,
    index: int,
    our_identity: str,
    client_address: str,
    account: TwilioAccount,
    caption: str | None,
    reply_to_medium_message_id: str | None,
) -> None:
    """Fetch one MMS media item from Twilio, ingest it, and bridge one served turn.

    ``MediaUrl{index}`` 307s to a foreign CDN; the fetch carries the account's HTTP Basic auth on
    the first hop only — the kit drops it on the cross-origin redirect, and the vendor URL is
    pre-signed. A transient fetch/read fault propagates (Twilio redelivers, the
    ``MessageSid`` claim is released); a permanent one (a gone media, an over-cap or
    disallowed body, no store) notifies the participant once and, when a caption rides this
    item, still bridges the caption as a text turn so it is never lost.
    """
    media_url = form[f"MediaUrl{index}"]
    content_type = form[f"MediaContentType{index}"]
    kind = inbound_media_kind_for_mime(content_type)
    provider_message_id = f"{message_sid}-{index}"
    try:
        async with open_media_stream(media_url, auth=account.basic_auth, follow_redirects=True) as stream:
            ingested = await tai42_app.media.ingest_media(
                source=stream.chunks,
                kind_hint=kind,
                declared_mime=content_type,
                filename=None,
                declared_size=stream.content_length,
                origin=MediaOrigin(
                    channel_id="twilio",
                    participant_identity=client_address,
                    message_id=provider_message_id,
                ),
                own=account.settings.media,
            )
    except MEDIA_FETCH_AND_INGEST_FAULTS as exc:
        if media_fault_is_transient(exc):
            # Transient (a 5xx/timeout at fetch, a torn body read): propagate so Twilio
            # redelivers — the ``MessageSid`` claim is released, so the redelivery is re-processed
            # rather than deduped away.
            raise
        await _reject_media_item(
            our_identity=our_identity,
            client_address=client_address,
            kind=kind,
            reason=media_rejection_reason(exc),
            caption=caption,
            declared_mime=content_type,
            message_sid=message_sid,
            index=index,
            reply_to_medium_message_id=reply_to_medium_message_id,
        )
        return

    text = caption if caption is not None else inbound_media_placeholder(kind, filename=ingested.item.filename)
    await tai42_app.conversations.accept(
        channel="twilio",
        our_identity=our_identity,
        client_address=client_address,
        cap_key=client_address,
        text=text,
        provider_message_id=provider_message_id,
        # Every item's record comes from the one message, so each carries its MessageSid.
        medium_message_id=message_sid,
        reply_to_medium_message_id=reply_to_medium_message_id,
        attachments=[ingested.item],
        # Twilio redelivers a 5xx: an over-bound set is dropped (logged and counted), never the
        # participant's message.
        params=bound_entry_params(
            build_inbound_media_params(
                door=CHANNEL_DOOR_NAME,
                kind=kind,
                media_id=ingested.media_id,
                mime_type=ingested.mime,
                sha256=ingested.sha256,
                filename=ingested.item.filename,
                size=ingested.size,
            ),
            mode=OverBoundParamsMode.DROP,
            door=CHANNEL_DOOR_NAME,
        ),
    )


async def _reject_media_item(
    *,
    our_identity: str,
    client_address: str,
    kind: InboundMediaKind,
    reason: InboundRejectionReason,
    caption: str | None,
    declared_mime: str,
    message_sid: str,
    index: int,
    reply_to_medium_message_id: str | None,
) -> None:
    """Notify the participant once that one media could not be received, then keep any caption.

    The notice is claimed under a per-item delivery key (``f"{message_sid}:media:{index}:rejected"`` —
    which cannot collide with a bare ``MessageSid``, as Twilio sids carry no colon) and marked handled
    once the rejection seam returns, so a redelivery driven by a SIBLING item's transient fault
    never repeats a rejection already handled. The seam logs a failed send of the notice and does
    not raise, so that item is not notified again; a fault the seam propagates (a route-resolution
    store fault) releases the item's claim and reaches the door's guard, so the retry notifies. When
    the item carried the message ``Body`` as a caption, that text is still bridged as a turn (with
    the kind/mime parity params but no served reference — the media does not exist); that turn is
    idempotent under its ``provider_message_id``.
    """
    claim = await claim_delivery(f"{message_sid}:media:{index}:rejected")
    if claim is not None:
        async with settle_delivery(claim):
            await tai42_app.conversations.notify_inbound_rejected(
                channel_id="twilio",
                recipient=client_address,
                sender_identity=our_identity,
                kind=kind.value,
                reason=reason,
            )
    if caption is not None:
        await tai42_app.conversations.accept(
            channel="twilio",
            our_identity=our_identity,
            client_address=client_address,
            cap_key=client_address,
            text=caption,
            provider_message_id=f"{message_sid}-{index}",
            medium_message_id=message_sid,
            reply_to_medium_message_id=reply_to_medium_message_id,
            params=bound_entry_params(
                build_inbound_media_params(door=CHANNEL_DOOR_NAME, kind=kind, mime_type=declared_mime),
                mode=OverBoundParamsMode.DROP,
                door=CHANNEL_DOOR_NAME,
            ),
        )


@tai42_app.http.custom_route(
    f"{STATUS_PATH}/{{identity}}",
    door=CHANNEL_DOOR_NAME,
    methods=["POST"],
    summary="Twilio delivery status webhook",
    tags=["channels"],
    response_model=None,
    no_body_reason="Twilio delivery-status webhook: 204/plain-text",
)
async def twilio_status(request: Request) -> Response:
    """Ingest a Twilio-signed delivery-status callback for a bridge outbound message.

    The path names the number the message went out from: the properties of a status vary by medium,
    so none of them is relied on to name the account.
    ``failed``/``undelivered`` → record FAILED; ``delivered`` → DELIVERED; ``read`` (the
    recipient opened the message, so it was delivered) → DELIVERED; every intermediate
    status (queued/sent/sending/...) is a benign no-op. A status for a
    ``MessageSid`` the bridge does not track is acked, never a 5xx — the provider
    must not retry a message we do not own.
    """
    try:
        form_pairs = await _read_form_pairs(request)
        await _authenticated_account(request, form_pairs, request.path_params["identity"])
    except (RequestBodyTooLargeError, SignatureRejectedError) as exc:
        return _auth_error_response(exc, "status")

    form = dict(form_pairs)
    message_sid = form.get("MessageSid")
    if not message_sid:
        return PlainTextResponse("missing MessageSid", status_code=400)
    status = form.get("MessageStatus")
    if not status:
        return PlainTextResponse("missing MessageStatus", status_code=400)

    receipt = _DELIVERY_RECEIPTS.get(status)
    if receipt is None:
        return Response(status_code=204)

    try:
        await tai42_app.conversations.record_delivery_status(
            "twilio", message_sid, receipt, errors=form.get("ErrorCode")
        )
    except LookupError as exc:
        # Not a bridge outbound: it may be a ``notify_user`` send with no conversation
        # record. Post the receipt onto the originating trace via the send-outcome index;
        # only a genuine miss (neither the bridge nor such a send owns the id) keeps the
        # untracked-message log.
        if not await tai42_app.channels.record_send_receipt(
            "twilio", message_sid, receipt, errors=form.get("ErrorCode")
        ):
            logger.info("twilio status for untracked message %s ignored: %s", message_sid, exc)
    return Response(status_code=204)
