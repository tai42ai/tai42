"""The Twilio REST calls made with a connection's credential: the message send and the account read.

Each goes under ``{api}/Accounts/{AccountSid}`` with HTTP Basic auth (``AccountSid:AuthToken``) via
the kit's pooled ``HttpxClient``. A message gets exactly ONE send attempt — the Messages API has no
idempotency key, so retrying an ambiguous failure risks texting the human twice. Any failure raises
``ChannelDeliveryError``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence

import httpx
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelDeliveryError
from tai42_kit.clients.impl.http import HttpxClient

from tai42_channel_twilio.connection import TwilioAccount
from tai42_channel_twilio.settings import twilio_settings

logger = logging.getLogger(__name__)

# Twilio's error code for a refused credential: a wrong or deleted token, a suspended or closed account.
_CREDENTIAL_REFUSED_CODE = 20003


async def send_message(
    account: TwilioAccount, *, to: str, body: str, status_callback: str, media_urls: Sequence[str] = ()
) -> str:
    """Send one SMS/MMS/WhatsApp message from ``account``'s number; return its ``MessageSid``.

    Twilio posts the message's status changes to ``status_callback``. ``media_urls`` attach as
    MMS/WhatsApp media: each is a repeated ``MediaUrl`` form field Twilio fetches and delivers
    alongside the ``Body``. Twilio requires a publicly fetchable url per item (the channel refuses a
    ``data:`` image before calling here) and bounds one message's media count — a send past that
    bound is Twilio's own loud rejection below, never a silent drop.

    ``body`` may be EMPTY for a media-only send: the ``Body`` field is then OMITTED, which Twilio
    accepts when media is present. Every text send passes a non-blank ``body``.

    Raises ``ChannelDeliveryError`` on transport failure or a non-2xx response; a refusal of the
    credential itself is also written on the connection. Never retries.
    """
    settings = twilio_settings()
    form: dict[str, str | list[str]] = {"To": to, "From": account.number, "StatusCallback": status_callback}
    if body:
        form["Body"] = body
    if media_urls:
        # httpx encodes a list value as a repeated ``MediaUrl`` field — Twilio's wire
        # shape for multiple media on one message.
        form["MediaUrl"] = list(media_urls)
    try:
        async with tai42_app.clients.client_ctx(HttpxClient, timeout=settings.http_timeout_seconds) as client:
            response = await client.post(f"{_account_url(account)}/Messages.json", data=form, auth=account.basic_auth)
    except httpx.HTTPError as exc:
        raise ChannelDeliveryError(f"Twilio send failed in transport: {exc!r}") from exc
    if response.status_code not in (200, 201):
        detail = _error_detail(response)
        if _refuses_credential(response):
            await _write_refusal(account, detail)
        raise ChannelDeliveryError(f"Twilio rejected the send: HTTP {response.status_code}: {detail}")
    sid = response.json().get("sid")
    if not sid:
        raise ChannelDeliveryError("Twilio accepted the send but returned no MessageSid")
    return sid


async def read_account(account: TwilioAccount) -> str | None:
    """Ask Twilio whether ``account``'s credential stands: ``None``, or Twilio's text where it is refused.

    Raises ``ChannelDeliveryError`` on any other failure, which says nothing of the credential.
    """
    settings = twilio_settings()
    try:
        async with tai42_app.clients.client_ctx(HttpxClient, timeout=settings.http_timeout_seconds) as client:
            response = await client.get(f"{_account_url(account)}.json", auth=account.basic_auth)
    except httpx.HTTPError as exc:
        raise ChannelDeliveryError(f"Twilio account read failed in transport: {exc!r}") from exc
    if response.status_code == 200:
        return None
    detail = _error_detail(response)
    if _refuses_credential(response):
        return detail
    raise ChannelDeliveryError(f"Twilio rejected the account read: HTTP {response.status_code}: {detail}")


def _account_url(account: TwilioAccount) -> str:
    return f"{twilio_settings().api_base_url}/Accounts/{account.account_sid}"


async def _write_refusal(account: TwilioAccount, detail: str) -> None:
    """Write the refused credential on its connection; a failing write leaves the send's refusal the answer."""
    try:
        await tai42_app.connectors.write_error(account.connection_id, detail)
    except Exception:
        logger.exception("twilio: the refused credential of connection %s could not be written", account.connection_id)


def _refuses_credential(response: httpx.Response) -> bool:
    """Whether Twilio's error names the credential itself, by its error code."""
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("code") == _CREDENTIAL_REFUSED_CODE


# Twilio's REST error object, in the vendor's documented field order.
_ERROR_FIELDS = ("code", "message", "status", "more_info")


def _error_detail(response: httpx.Response) -> str:
    """Twilio's full documented error object from the parsed body, else raw text.

    Each present field renders as a ``name=<render>`` token in Twilio's fixed order
    — ``repr(value)`` for a scalar, compact sorted JSON for a list/dict — joined by
    one space; the whole is bounded to 500 chars so an HTML error page cannot flood
    the exception. A non-JSON body, or a body that is not a dict, falls back to the
    raw response text (also bounded).
    """
    try:
        payload = response.json()
    except ValueError:
        return response.text[:500]
    if not isinstance(payload, dict):
        return response.text[:500]
    tokens: list[str] = []
    for name in _ERROR_FIELDS:
        if name not in payload:
            continue
        value = payload[name]
        if isinstance(value, (list, dict)):
            render = json.dumps(value, sort_keys=True, separators=(",", ":"))
        else:
            render = repr(value)
        tokens.append(f"{name}={render}")
    return " ".join(tokens)[:500]
