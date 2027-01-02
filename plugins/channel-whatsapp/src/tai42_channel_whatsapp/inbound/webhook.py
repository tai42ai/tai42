"""The HTTP route and per-batch dispatch for Meta's single webhook endpoint."""

from __future__ import annotations

import json
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.connectors.models import ConnectionRefusal
from tai42_kit.conversations.inbound_claim import DeliveryInFlightError
from tai42_kit.net.request_body import RequestBodyTooLargeError
from tai42_kit.settings import NotConfiguredError

from tai42_channel_whatsapp.channel_door import CHANNEL_DOOR_NAME, CHANNEL_NAME
from tai42_channel_whatsapp.connection import SendingNumber, number_by_account
from tai42_channel_whatsapp.inbound.account_events import ACCOUNT_UPDATE_FIELD, handle_account_event
from tai42_channel_whatsapp.inbound.auth import (
    SignatureRejectedError,
    auth_error_response,
    authenticated_body,
    verify_handshake,
)
from tai42_channel_whatsapp.inbound.envelope import WebhookValue, as_list, iter_values
from tai42_channel_whatsapp.inbound.messages import handle_message
from tai42_channel_whatsapp.inbound.status import handle_status

tai42_app.channels.declare_door(CHANNEL_NAME, __name__)

logger = logging.getLogger(__name__)


@tai42_app.http.custom_route(
    "/inbound",
    door=CHANNEL_DOOR_NAME,
    methods=["GET", "POST"],
    summary="WhatsApp webhook (verification + messages + delivery statuses)",
    tags=["channels"],
    response_model=None,
    no_body_reason="Meta/WhatsApp webhook: GET hub-challenge echo, POST vendor ack",
    success_media_types={"GET": ("text/plain",)},
)
async def whatsapp_inbound(request: Request) -> Response:
    """Meta's single webhook endpoint: GET verification, POST message/status events.

    POST order is load-bearing: bounded body read (413) → X-Hub-Signature-256
    (nothing trusted before it) → parse → dispatch. A single POST batches many
    entries/changes/messages/statuses; every one is processed. Each status records
    a delivery receipt; an account event is written on the connections it takes out of
    use; a value's messages read the connection of the number they came to once, and each
    runs the wamid claim → pending-question correlation → bridge on a MISS. Messages to a
    number no connection serves are logged and dropped before any claim, and a bridge
    message with no route is logged and skipped (the provider must not retry either). A
    propagating (non-LookupError) failure surfaces as a 5xx so Meta redelivers the whole
    batch — safe because each message is claimed on its own wamid, so already-handled ones are skipped.
    With no such failure, a message another delivery is handling now answers the batch
    503, so Meta redelivers it once that delivery has finished.
    """
    if request.method == "GET":
        return verify_handshake(request)

    try:
        raw = await authenticated_body(request)
    except (NotConfiguredError, RequestBodyTooLargeError, SignatureRejectedError) as exc:
        return auth_error_response(exc)

    try:
        payload = json.loads(raw)
    except ValueError:
        return PlainTextResponse("invalid JSON", status_code=400)

    failures: list[Exception] = []
    for event in iter_values(payload):
        failures.extend(await _process_event(event))
    # An earlier item's failure never abandons later independent items: they commit their own
    # claim/correlation above, then the batch fails for the failed items only, which retry under
    # their own wamids on redelivery. A real failure outranks a message still in flight.
    first_real = next((failure for failure in failures if not isinstance(failure, DeliveryInFlightError)), None)
    if first_real is not None:
        raise first_real
    if failures:
        logger.info(
            "whatsapp inbound %s being handled by another delivery; batch answered 503",
            ", ".join(str(failure) for failure in failures),
        )
        return PlainTextResponse("delivery in flight", status_code=503)
    return Response(status_code=200)


async def _process_event(event: WebhookValue) -> list[Exception]:
    """Dispatch one webhook value, returning the propagating failures in order.

    An account event is handled whole; any other value's statuses, then its messages, are all
    processed even if some fail. A non-object ``statuses``/``messages`` item is odd and skipped
    (logged), never a 500. A per-item propagating (non-LookupError) failure does not abort the
    batch — it is remembered so the caller can answer for the batch.
    """
    if event.field == ACCOUNT_UPDATE_FIELD:
        try:
            await handle_account_event(event)
        except Exception as exc:
            return [exc]
        return []
    failures: list[Exception] = []
    for status in _objects(event.value, "statuses"):
        try:
            await handle_status(status)
        except Exception as exc:
            failures.append(exc)
    messages = _objects(event.value, "messages")
    if not messages:
        return failures
    try:
        number = await _receiving_number(event.value, messages)
    except Exception as exc:
        return [*failures, exc]
    if number is None:
        return failures
    for message in messages:
        try:
            await handle_message(message, number)
        except Exception as exc:
            failures.append(exc)
    return failures


def _objects(value: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """The objects of the list ``value`` holds under ``key``; any other item is logged and left out."""
    objects: list[dict[str, Any]] = []
    for index, item in enumerate(as_list(value.get(key))):
        if isinstance(item, dict):
            objects.append(item)
        else:
            logger.warning("whatsapp %s[%d] is not an object but %s; skipping", key, index, type(item).__name__)
    return objects


async def _receiving_number(value: dict[str, Any], messages: list[dict[str, Any]]) -> SendingNumber | None:
    """The number ``value``'s ``messages`` came to, or ``None``, logged, where no connection of it is served."""
    metadata = value.get("metadata")
    phone_number_id = metadata.get("phone_number_id") if isinstance(metadata, dict) else None
    if not isinstance(phone_number_id, str) or not phone_number_id:
        reason = "the webhook names no phone_number_id"
    else:
        number = await number_by_account(phone_number_id)
        if isinstance(number, SendingNumber):
            return number
        reason = (
            number.text if isinstance(number, ConnectionRefusal) else f"the number {phone_number_id} has no connection"
        )
    logger.warning("whatsapp inbound %s dropped: %s", ", ".join(str(message.get("id")) for message in messages), reason)
    return None
