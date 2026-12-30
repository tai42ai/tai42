"""The Meta Graph transport and error policy every WhatsApp Graph call shares.

:func:`send_request` sends one already-built request through the kit's pooled
``HttpxClient`` and maps a transport fault to a ``ChannelDeliveryError`` and a non-2xx
answer to a :class:`GraphRefusedError`, each carrying the transient/hard classification
and Meta's ``Retry-After``. It never retries; the central caller decides.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
from pydantic import SecretStr
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelDeliveryError
from tai42_kit.clients.impl.http import HttpxClient
from tai42_kit.net.transient_http import is_transient_status, retry_after_seconds

from tai42_channel_whatsapp.settings import whatsapp_settings

# Meta ``error.code`` values that mean throttled, not refused: the app request
# limit (4), the rate limit hit (80007), the throughput limit (130429), the spam
# rate limit (131048), and the per-pair rate limit (131056).
_RATE_LIMIT_CODES = frozenset({4, 80007, 130429, 131048, 131056})

# Meta ``error.code`` values that refuse the access token itself: the app user could not be
# authenticated (0), the token has expired (190).
_CREDENTIAL_CODES = frozenset({0, 190})


class GraphRefusedError(ChannelDeliveryError):
    """Meta answered a Graph call with a refusal.

    ``code`` is Meta's ``error.code``, ``None`` where the answer carries none; ``vendor_text`` is
    Meta's own message, or the answer's text where it carries none; ``refuses_credential`` is whether
    the refusal is of the access token itself.
    """

    def __init__(
        self,
        message: str,
        *,
        code: int | None,
        vendor_text: str,
        retryable: bool = False,
        retry_after: float | None = None,
    ) -> None:
        """Build the refusal with Meta's code and text and the caller's retry classification."""
        super().__init__(message, retryable=retryable, retry_after=retry_after)
        self.code = code
        self.vendor_text = vendor_text
        self.refuses_credential = code in _CREDENTIAL_CODES


def bearer_headers(access_token: SecretStr) -> dict[str, str]:
    """The header that carries ``access_token`` on a request to Meta."""
    return {"Authorization": f"Bearer {access_token.get_secret_value()}"}


async def send_request(
    url: str,
    payload: dict[str, object] | None = None,
    *,
    access_token: SecretStr | None,
    method: str = "post",
    params: dict[str, str] | None = None,
) -> httpx.Response:
    """Send one already-built request to a graph ``url`` and return its 2xx response.

    The single auth + transport + error-classification seam shared by every Graph call.
    ``access_token`` is the call's Bearer token; ``None`` sends no ``Authorization`` header.
    ``method`` is ``"post"`` (JSON ``payload`` body), ``"get"`` (query ``params``, no
    body) or ``"delete"`` (no body). Raises ``ChannelDeliveryError`` on a transport failure
    and :class:`GraphRefusedError` on a non-2xx response.
    Never retries: the raised error carries the transient/hard classification the
    central caller retries on. Body extraction (wamid, flow id, list page) is the caller's.
    """
    headers = {} if access_token is None else bearer_headers(access_token)
    timeout = whatsapp_settings().http_timeout_seconds
    try:
        async with tai42_app.clients.client_ctx(HttpxClient, timeout=timeout) as client:
            if method == "get":
                response = await client.get(url, params=params, headers=headers)
            elif method == "delete":
                response = await client.delete(url, headers=headers)
            else:
                response = await client.post(url, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        # A transport fault may have landed Meta-side; a re-send is accepted —
        # both sends carry the same reply correlation.
        raise ChannelDeliveryError(f"WhatsApp send failed in transport: {exc!r}", retryable=True) from exc
    if response.status_code not in (200, 201):
        body = parse_json(response)  # parsed once: the detail and the classification share it
        error = _error_object(body)
        code = error.get("code")
        detail = _error_detail(response, error)
        retryable, retry_after = _retry_policy(response, code)
        raise GraphRefusedError(
            f"WhatsApp rejected the send: HTTP {response.status_code}: {detail}",
            code=code,
            vendor_text=error.get("message") or detail,
            retryable=retryable,
            retry_after=retry_after,
        )
    return response


def parse_json(response: httpx.Response) -> Any:
    """The response body parsed as JSON, or ``None`` when it carries none."""
    try:
        return response.json()
    except ValueError:
        return None


# Meta's Graph ``error`` object fields, in the vendor's documented order — every
# one the operator's diagnostic needs, none dropped.
_ERROR_FIELDS = (
    "code",
    "error_subcode",
    "type",
    "message",
    "error_user_title",
    "error_user_msg",
    "error_data",
    "fbtrace_id",
)


def _error_object(payload: Any) -> dict[str, Any]:
    """Meta's ``error`` object of a parsed refusal body, empty where it carries none."""
    error = payload.get("error") if isinstance(payload, dict) else None
    return error if isinstance(error, dict) else {}


def _error_detail(response: httpx.Response, error: dict[str, Any]) -> str:
    """Meta's full documented ``error`` object, else the raw response text.

    Each present field renders as a ``name=<render>`` token in the vendor's fixed
    order — ``repr(value)`` for a scalar, compact sorted JSON for ``error_data`` —
    joined by one space; the whole is bounded to 500 chars so an HTML error page
    cannot flood the exception. An empty ``error`` falls back to the raw response text
    (also bounded).
    """
    if not error:
        return response.text[:500]
    tokens: list[str] = []
    for name in _ERROR_FIELDS:
        if name not in error:
            continue
        value = error[name]
        if isinstance(value, (list, dict)):
            render = json.dumps(value, sort_keys=True, separators=(",", ":"))
        else:
            render = repr(value)
        tokens.append(f"{name}={render}")
    return " ".join(tokens)[:500]


def _retry_after(response: httpx.Response) -> float | None:
    """The seconds Meta's ``Retry-After`` asks for, or ``None`` when it is absent or unreadable.

    An unreadable value leaves the wait to the caller's backoff.
    """
    try:
        return retry_after_seconds(response.headers.get("Retry-After"))
    except ValueError:
        return None


def _retry_policy(response: httpx.Response, code: object) -> tuple[bool, float | None]:
    """Whether a rejected send may be re-attempted, and the seconds Meta asked the caller to wait.

    A ``Retry-After`` header is honored on every transient rejection, not only the
    429.

    Transient: a transient HTTP status (408, 429, any 5xx), or a Meta rate-limit
    ``error.code`` whatever the status. Everything else — a recipient outside the allowed list (131030),
    a send past the 24-hour window (131047), an expired token (190), any other
    4xx, an unreadable body — is a hard rejection a fresh attempt cannot fix.
    """
    if is_transient_status(response.status_code) or code in _RATE_LIMIT_CODES:
        return True, _retry_after(response)
    return False, None
