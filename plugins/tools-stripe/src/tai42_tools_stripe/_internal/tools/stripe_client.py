"""Direct Stripe REST client and interaction-callback bridge for the Stripe payment tools.

Speaks Stripe's REST API through tai42-kit's curl client (no ``stripe`` SDK): creates, expires and
lists Checkout Sessions, creates, lists and deletes webhook endpoints, asserts a Stripe object's
``livemode`` against the configured key's mode, builds the whitelisted answer, and POSTs it to the
interaction callback door under the platform's callback pin with a bounded transient retry.

Facts pinned here are read from Stripe's published docs (https://docs.stripe.com) and nowhere else:

- GA API version ``2026-06-24.dahlia`` (docs.stripe.com/api/versioning), sent as ``Stripe-Version``.
- The create body is form-encoded with bracket notation
  ``line_items[0][price_data][product_data][name]`` and ``metadata[<key>]``
  (docs.stripe.com/api/checkout/sessions/create); ``success_url`` is optional at Stripe.
- The list call filters on ``created[gte]`` and ``status``, pages with the ``starting_after``
  cursor, and caps ``limit`` at 100 (docs.stripe.com/api/checkout/sessions/list).
- ``payment_status`` is one of ``paid`` / ``unpaid`` / ``no_payment_required`` and ``amount_total``
  is the total after tax and discounts (docs.stripe.com/api/checkout/sessions/object).
- Secret keys are ``sk_live_`` / ``sk_test_`` and restricted keys ``rk_live_`` / ``rk_test_``
  (docs.stripe.com/keys); metadata allows 50 keys of up to 40 chars with 500-char values
  (docs.stripe.com/api/metadata).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
from typing import Any, cast
from urllib.parse import quote, urlencode

from curl_cffi import CurlError
from pydantic import Field, SecretStr
from pydantic_settings import SettingsConfigDict
from tai42_contract.app import tai42_app
from tai42_contract.connectors import ResolvedConnection
from tai42_kit.clients.impl.curl import CurlClient
from tai42_kit.interactions import pin_callback_url
from tai42_kit.net.transient_http import is_transient_status, retry_after_seconds
from tai42_kit.settings import TaiBaseSettings, settings_cache

_logger = logging.getLogger(__name__)

# The Stripe REST API version every request in this module pins. Direct REST carries no
# SDK-pinned version, and an unpinned request is served the ACCOUNT's dashboard-selected
# version -- so the response shape would vary per deployment and could change without a
# release. Read from Stripe's published API-version docs (docs.stripe.com/api/versioning).
STRIPE_API_VERSION = "2026-06-24.dahlia"

# The door answers 429 with a ``Retry-After`` in seconds; the client waits exactly that, capped at
# ``RETRY_AFTER_MAX_SECONDS`` against a hostile or broken header.
RETRY_AFTER_MAX_SECONDS = 90

# The bounded transient-retry ladder for a callback-door POST: 5 attempts total, base delay 0.5s,
# factor 2, with a small positive jitter fraction. The four computed delays are ~0.5s, 1s, 2s, 4s;
# their sum (~7.5s) is the ladder's budget, a description of the computed ladder rather than a
# ceiling on waiting -- an honoured Retry-After deliberately exceeds it.
_RETRY_ATTEMPTS = 5
_RETRY_BASE_DELAY = 0.5
_RETRY_FACTOR = 2
_RETRY_JITTER_FRACTION = 0.1

# Stripe's list-endpoint per-page maximum, and the hard page ceiling the reconciler lists under.
# An unchecked page loop is not a bound at all: a truncated reconciliation run would report a clean
# summary while leaving paid sessions unanswered, exactly the silent failure the design forbids.
_LIST_LIMIT = 100
_LIST_PAGE_CEILING = 50

# Indirection points so tests can observe the backoff without waiting and make the jitter
# deterministic; nothing else reads them.
_sleep = asyncio.sleep
_rng = random.Random()  # noqa: S311 non-cryptographic randomness (jitter/backoff/id)


class StripeLivemodeMismatchError(Exception):
    """A Stripe object's ``livemode`` disagrees with the configured key's mode.

    Its own type because a cross-mode object is not one object's bad luck -- it means the process
    holds the wrong-mode key -- so a batch caller collects it into ``failed`` and raises rather than
    treating it as a per-object verdict.
    """


class CallbackDoorError(Exception):
    """A non-2xx verdict from the interaction callback door, carrying the door's status and body.

    ``__str__`` is the fixed, status-bearing literal a downstream log grep matches on; the
    reconciler branches on ``.status`` (404 -> expired, 400 -> rejected, else -> failed) rather
    than reading the message.
    """

    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self.body = body
        super().__init__(f"callback door refused the answer: HTTP {status} {body}")


class StripeSettings(TaiBaseSettings):
    """Stripe payment-tool configuration.

    Read from ``STRIPE_``-prefixed env plus two unprefixed platform names that the tools share with the rest of
    the deployment.
    """

    model_config = SettingsConfigDict(env_prefix="STRIPE_")

    api_base: str = Field(
        default="https://api.stripe.com",
        description="Origin of the Stripe API; change it only to point at a test stand-in.",
    )
    request_timeout_seconds: float = Field(default=20, description="Longest one call to Stripe may take, in seconds.")
    reconcile_answer_interval_seconds: float = Field(
        default=1.2,
        ge=0,
        description="Seconds the reconcile tool waits between the answers it posts; 0 posts them without waiting.",
    )
    bridge_callback_secret: SecretStr | None = Field(
        default=None,
        validation_alias="TAI_BRIDGE_CALLBACK_SECRET",
        description=(
            "Shared secret the Stripe tools send in the X-TAI-Bridge-Secret header when they post an answer to the "
            "platform's callback endpoint. Required to post answers."
        ),
    )


@settings_cache
def stripe_settings() -> StripeSettings:
    return StripeSettings()


#: The field of the connector's way that holds the pasted Stripe secret key.
SECRET_KEY_FIELD = "secret_key"  # noqa: S105 the name of a field, not a secret value


def _secret_key(connection: ResolvedConnection) -> str:
    """The Stripe secret key ``connection`` holds, revealed.

    A connection that holds no key, or an empty one, raises, so ``Authorization: Bearer`` with no
    key never reaches Stripe. This is the module's only read path for the value, so the error is
    identical on every path -- including the one that never talks to Stripe.
    """
    key = connection.credential.fields.get(SECRET_KEY_FIELD)
    if key is None or not key.get_secret_value():
        raise ValueError(f"connection {connection.id} holds no Stripe secret key")
    return key.get_secret_value()


def _expected_livemode(connection: ResolvedConnection) -> bool:
    """The livemode the configured key implies.

    ``True`` for ``sk_live_``/``rk_live_``, ``False`` for ``sk_test_``/``rk_test_``. Restricted keys are recognised
    deliberately -- they are Stripe's recommended integration credential. Any other prefix raises rather than
    guessing a mode; the key value is never echoed, so no secret can reach a log.
    """
    key = _secret_key(connection)
    if key.startswith(("sk_live_", "rk_live_")):
        return True
    if key.startswith(("sk_test_", "rk_test_")):
        return False
    raise ValueError(
        f"the Stripe secret key of connection {connection.id} has an unrecognised key prefix; "
        "expected one of sk_live_, sk_test_, rk_live_, rk_test_"
    )


def _assert_livemode(connection: ResolvedConnection, obj: dict[str, Any]) -> None:
    """Raise ``StripeLivemodeMismatchError`` unless the Stripe object's ``livemode`` matches the key's mode.

    ``livemode`` is a required boolean: a missing or non-bool value raises loudly.
    """
    expected = _expected_livemode(connection)
    actual = obj.get("livemode")
    if not isinstance(actual, bool):
        raise ValueError(f"Stripe object 'livemode' is missing or not a boolean: {actual!r}")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour
    if actual != expected:
        raise StripeLivemodeMismatchError(
            f"Stripe object livemode is {actual} but the configured key expects livemode {expected}"
        )


async def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    data: str | None = None,
    params: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], str]:
    """Issue one request through a fresh curl session and return ``(status, lowercased headers, body text)``.

    Redirects are OFF: the callback POST carries ``X-TAI-Bridge-Secret`` and both
    Stripe calls carry ``Authorization: Bearer <key>``, and libcurl replays custom headers across a
    redirect hop -- a 302 off a validated origin would hand those headers to another host.
    """
    session_ctx = tai42_app.clients.client_ctx(CurlClient, session_params={}, fresh=True)
    async with session_ctx as session:
        resp = await session.request(
            url=url,
            method=cast("Any", method),
            headers=headers,
            data=data,
            params=params,
            timeout=stripe_settings().request_timeout_seconds,
            allow_redirects=False,
        )
        resp_headers = {key.lower(): value for key, value in resp.headers.items() if value is not None}
        return resp.status_code, resp_headers, resp.text


async def create_checkout_session(
    connection: ResolvedConnection,
    *,
    amount: int,
    currency: str,
    product_name: str,
    success_url: str,
    cancel_url: str | None,
    metadata: dict[str, str],
    idempotency_basis: str,
) -> dict[str, Any]:
    """POST ``/v1/checkout/sessions`` for a one-line ``mode=payment`` session and return the response JSON whole.

    A non-2xx raises loudly with Stripe's status and message (never a silent
    default), and no request-header content is ever echoed into the raised text.

    The ``Idempotency-Key`` is deterministic -- ``"tai-" + sha256(idempotency_basis)`` -- so a
    retried create for the SAME logical request (identical ``idempotency_basis``) returns Stripe's
    stored original session instead of minting a second. The caller supplies a basis that uniquely
    identifies the request (a per-ask callback URL, or a canonical hash of the request's arguments).
    """
    pairs: list[tuple[str, str]] = [
        ("mode", "payment"),
        ("success_url", success_url),
        ("line_items[0][price_data][currency]", currency),
        ("line_items[0][price_data][unit_amount]", str(amount)),
        ("line_items[0][price_data][product_data][name]", product_name),
        ("line_items[0][quantity]", "1"),
    ]
    if cancel_url is not None:
        pairs.append(("cancel_url", cancel_url))
    for key, value in metadata.items():
        pairs.append((f"metadata[{key}]", value))

    idempotency_key = "tai-" + hashlib.sha256(idempotency_basis.encode()).hexdigest()
    headers = {
        "Authorization": f"Bearer {_secret_key(connection)}",
        "Stripe-Version": STRIPE_API_VERSION,
        "Idempotency-Key": idempotency_key,
        "Content-Type": "application/x-www-form-urlencoded",
    }
    url = f"{stripe_settings().api_base}/v1/checkout/sessions"
    status, _resp_headers, text = await _http_request("POST", url, headers=headers, data=urlencode(pairs))
    if not 200 <= status < 300:
        raise ValueError(f"Stripe checkout session create failed: HTTP {status} {text}")
    return json.loads(text)


async def expire_checkout_session(connection: ResolvedConnection, session_id: str) -> dict[str, Any]:
    """POST ``/v1/checkout/sessions/{session_id}/expire`` and return the response JSON whole.

    Stripe expires only a session whose ``status`` is ``open``; an already-completed or
    already-expired session is a Stripe 400 that RAISES with Stripe's status and message like any
    other non-2xx -- never caught, never remapped to success. No request-header content is ever
    echoed into the raised text.
    """
    headers = {
        "Authorization": f"Bearer {_secret_key(connection)}",
        "Stripe-Version": STRIPE_API_VERSION,
    }
    # ``session_id`` is caller input; percent-encode the whole segment (``safe=""`` encodes ``/ ? #``)
    # so it cannot escape into a different API path.
    url = f"{stripe_settings().api_base}/v1/checkout/sessions/{quote(session_id, safe='')}/expire"
    status, _resp_headers, text = await _http_request("POST", url, headers=headers)
    if not 200 <= status < 300:
        raise ValueError(f"Stripe checkout session expire failed: HTTP {status} {text}")
    return json.loads(text)


async def list_checkout_sessions(connection: ResolvedConnection, created_gte: int) -> list[dict[str, Any]]:
    """GET all completed Checkout Sessions created at or after ``created_gte`` (unix seconds).

    Follows Stripe's ``starting_after`` cursor.
    ``status=complete`` narrows server-side (only a completed session can be paid); the caller
    still tests ``payment_status == "paid"`` because they are different fields. The loop terminates
    on ``has_more == false`` and on an empty page, and RAISES at a hard ceiling of
    ``_LIST_PAGE_CEILING`` pages -- naming the ceiling and the ``created_gte`` it was listing from,
    which is all this function holds -- rather than truncating a reconciliation run silently.
    """
    url = f"{stripe_settings().api_base}/v1/checkout/sessions"
    headers = {
        "Authorization": f"Bearer {_secret_key(connection)}",
        "Stripe-Version": STRIPE_API_VERSION,
    }
    sessions: list[dict[str, Any]] = []
    starting_after: str | None = None
    pages = 0
    while True:
        if pages >= _LIST_PAGE_CEILING:
            raise ValueError(
                f"Stripe checkout session list exceeded its {_LIST_PAGE_CEILING}-page ceiling "
                f"({_LIST_PAGE_CEILING * _LIST_LIMIT} sessions) listing created[gte]={created_gte}"
            )
        params = {"created[gte]": str(created_gte), "status": "complete", "limit": str(_LIST_LIMIT)}
        if starting_after is not None:
            params["starting_after"] = starting_after
        status, _resp_headers, text = await _http_request("GET", url, headers=headers, params=params)
        if not 200 <= status < 300:
            raise ValueError(f"Stripe checkout session list failed: HTTP {status} {text}")
        payload = json.loads(text)
        pages += 1
        page = payload.get("data") or []
        if not page:
            break
        sessions.extend(page)
        if not payload.get("has_more"):
            break
        starting_after = page[-1]["id"]
    return sessions


async def create_webhook_endpoint(
    connection: ResolvedConnection, *, url: str, enabled_events: list[str]
) -> dict[str, Any]:
    """POST ``/v1/webhook_endpoints`` with the target ``url`` and ``enabled_events`` and return the response JSON whole.

    A non-2xx raises loudly with Stripe's status and message (never a silent
    default), and no request-header content is ever echoed into the raised text.

    The response carries the endpoint's signing ``secret`` -- Stripe reveals it ONLY on this create
    call and never again. This helper returns it inside the JSON and writes it nowhere.
    """
    pairs: list[tuple[str, str]] = [("url", url)]
    pairs.extend(("enabled_events[]", event) for event in enabled_events)
    headers = {
        "Authorization": f"Bearer {_secret_key(connection)}",
        "Stripe-Version": STRIPE_API_VERSION,
        "Content-Type": "application/x-www-form-urlencoded",
    }
    endpoint_url = f"{stripe_settings().api_base}/v1/webhook_endpoints"
    status, _resp_headers, text = await _http_request("POST", endpoint_url, headers=headers, data=urlencode(pairs))
    if not 200 <= status < 300:
        raise ValueError(f"Stripe webhook endpoint create failed: HTTP {status} {text}")
    return json.loads(text)


async def list_webhook_endpoints(connection: ResolvedConnection) -> list[dict[str, Any]]:
    """GET all of the account's webhook endpoints, following Stripe's ``starting_after`` cursor.

    Stripe never returns a signing ``secret`` on this call -- it is create-only. The loop terminates
    on ``has_more == false`` and on an empty page, and RAISES at a hard ceiling of
    ``_LIST_PAGE_CEILING`` pages -- naming the ceiling -- rather than truncating the listing silently.
    """
    url = f"{stripe_settings().api_base}/v1/webhook_endpoints"
    headers = {
        "Authorization": f"Bearer {_secret_key(connection)}",
        "Stripe-Version": STRIPE_API_VERSION,
    }
    endpoints: list[dict[str, Any]] = []
    starting_after: str | None = None
    pages = 0
    while True:
        if pages >= _LIST_PAGE_CEILING:
            raise ValueError(
                f"Stripe webhook endpoint list exceeded its {_LIST_PAGE_CEILING}-page ceiling "
                f"({_LIST_PAGE_CEILING * _LIST_LIMIT} endpoints)"
            )
        params = {"limit": str(_LIST_LIMIT)}
        if starting_after is not None:
            params["starting_after"] = starting_after
        status, _resp_headers, text = await _http_request("GET", url, headers=headers, params=params)
        if not 200 <= status < 300:
            raise ValueError(f"Stripe webhook endpoint list failed: HTTP {status} {text}")
        payload = json.loads(text)
        pages += 1
        page = payload.get("data") or []
        if not page:
            break
        endpoints.extend(page)
        if not payload.get("has_more"):
            break
        starting_after = page[-1]["id"]
    return endpoints


async def delete_webhook_endpoint(connection: ResolvedConnection, endpoint_id: str) -> dict[str, Any]:
    """DELETE ``/v1/webhook_endpoints/{endpoint_id}`` and return Stripe's deletion stub whole.

    A non-2xx raises loudly with Stripe's status and message; no request-header content is echoed.
    """
    headers = {
        "Authorization": f"Bearer {_secret_key(connection)}",
        "Stripe-Version": STRIPE_API_VERSION,
    }
    # ``endpoint_id`` is caller input; percent-encode the whole segment (``safe=""`` encodes ``/ ? #``)
    # so it cannot escape into a different API path.
    url = f"{stripe_settings().api_base}/v1/webhook_endpoints/{quote(endpoint_id, safe='')}"
    status, _resp_headers, text = await _http_request("DELETE", url, headers=headers)
    if not 200 <= status < 300:
        raise ValueError(f"Stripe webhook endpoint delete failed: HTTP {status} {text}")
    return json.loads(text)


def build_answer_payload(session: dict[str, Any]) -> dict[str, Any]:
    """The ONE place the whitelisted answer is built, so the bridge and the reconciler never differ in shape.

    ``metadata`` is deliberately absent -- it holds the ask's own
    ticket. Required fields are read directly (a missing one raises); ``customer_email`` is the
    only known-optional field and falls back from the flattened key to ``customer_details.email``.
    """
    email = session.get("customer_email")
    if email is None:
        email = (session.get("customer_details") or {}).get("email")
    return {
        "status": "paid",
        "session_id": session["id"],
        "payment_intent": session["payment_intent"],
        "amount_total": session["amount_total"],
        "currency": session["currency"],
        "customer_email": email,
    }


def _computed_backoff(attempt: int) -> float:
    base = _RETRY_BASE_DELAY * (_RETRY_FACTOR**attempt)
    return base + _rng.random() * base * _RETRY_JITTER_FRACTION


def _parse_retry_after(value: str) -> float | None:
    """A ``Retry-After`` header's wait in seconds, delta-seconds or HTTP-date.

    Returns the wait only when it is at or under ``RETRY_AFTER_MAX_SECONDS``; a larger or unreadable value returns
    ``None`` so the caller falls back to the computed backoff.
    """
    try:
        seconds = retry_after_seconds(value)
    except ValueError:
        return None
    if seconds is None or seconds > RETRY_AFTER_MAX_SECONDS:
        return None
    return seconds


def _transient_delay(status: int, resp_headers: dict[str, str], attempt: int) -> float:
    """The wait before the next attempt for a transient response.

    A 429's ``Retry-After`` is honoured IN FULL when usable (a shorter wait retries before the door is
    ready and burns the attempt); otherwise the computed backoff applies, and an unusable header is logged,
    never silently ignored and never a raise.
    """
    if status == 429:
        raw = resp_headers.get("retry-after")
        if raw is not None:
            honoured = _parse_retry_after(raw)
            if honoured is not None:
                return honoured
            _logger.warning(
                "callback door Retry-After %r is out of range or unparsable; using computed backoff",
                raw,
            )
    return _computed_backoff(attempt)


async def post_answer(callback_url: str, payload: dict[str, Any]) -> dict[str, Any]:
    """POST the answer JSON to the callback door under the platform's callback pin and a bounded transient retry.

    Sends the ``X-TAI-Bridge-Secret`` header.
    Missing and EMPTY ``TAI_BRIDGE_CALLBACK_SECRET`` are the same failure and both raise naming it:
    an empty secret would authenticate against a door whose verifier accepts the empty string.
    Transient failures (connection errors, 5xx, 408, 429) retry with exponential backoff; a 4xx
    verdict (400/401/403/404 and every other named 4xx) raises ``CallbackDoorError`` on the first
    response. After the attempt cap, RAISES naming the count and the last status/error -- never a
    swallowed failure or a ``None`` return.
    """
    prefix = tai42_app.interactions.callback_url_prefix()
    if prefix is None:
        raise ValueError("TAI_PUBLIC_BASE_URL is not set; the platform mints no callback URL to pin against")
    # Only the exact shape the platform mints passes; a refusal is a CallbackUrlRefusedError.
    pin_callback_url(callback_url, prefix=prefix)
    secret = stripe_settings().bridge_callback_secret
    if not (secret and secret.get_secret_value()):
        raise ValueError("TAI_BRIDGE_CALLBACK_SECRET is not set (missing or empty)")
    headers = {
        "X-TAI-Bridge-Secret": secret.get_secret_value(),
        "Content-Type": "application/json",
    }
    body = json.dumps(payload)

    last_status: int | None = None
    last_error: BaseException | None = None
    for attempt in range(_RETRY_ATTEMPTS):
        try:
            status, resp_headers, text = await _http_request("POST", callback_url, headers=headers, data=body)
        except CurlError as exc:
            last_status, last_error = None, exc
            if attempt == _RETRY_ATTEMPTS - 1:
                break
            await _sleep(_computed_backoff(attempt))
            continue
        if 200 <= status < 300:
            return json.loads(text)
        if not is_transient_status(status):
            raise CallbackDoorError(status, text)
        last_status, last_error = status, None
        if attempt == _RETRY_ATTEMPTS - 1:
            break
        await _sleep(_transient_delay(status, resp_headers, attempt))
    raise ValueError(
        f"callback door answer failed after {_RETRY_ATTEMPTS} attempts; "
        f"last status={last_status} last error={last_error!r}"
    )
