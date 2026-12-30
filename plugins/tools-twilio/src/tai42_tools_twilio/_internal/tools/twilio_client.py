"""Direct Twilio REST client for the number-provisioning tools.

Speaks Twilio's 2010-04-01 REST API through tai42-kit's curl client with HTTP
Basic auth (``AccountSid:AuthToken``): lists an account's IncomingPhoneNumbers to
paging exhaustion, reads one number resource, and updates a number's ``SmsUrl``.

Every non-2xx raises ``ValueError`` loudly with the status and body and is never
caught or remapped. The ``Authorization`` header is never echoed into a raise, and
redirects are OFF so libcurl cannot replay the Basic-auth header onto a redirect
host.

The account SID and auth token are those of the connection each client call is
handed; one that lacks either raises naming the connection.
"""

from __future__ import annotations

import base64
import json
from typing import Any, cast
from urllib.parse import quote, urlencode, urljoin

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_contract.app import tai42_app
from tai42_contract.connectors import ResolvedConnection
from tai42_kit.clients.impl.curl import CurlClient
from tai42_kit.settings import TaiBaseSettings, settings_cache

# Hard ceiling on the paging loop: an unbounded follow of ``next_page_uri`` is not
# a bound at all, so a looping or hostile cursor would spin forever. Twilio's
# default page size is 50, so this covers 5000 numbers before raising.
_LIST_PAGE_CEILING = 100


class TwilioSettings(TaiBaseSettings):
    """Twilio provisioning-tool configuration, read from the ``CHANNEL_TWILIO_`` env group.

    Shared with the deployment's Twilio channel: the same REST base and timeout configure both.
    """

    model_config = SettingsConfigDict(env_prefix="CHANNEL_TWILIO_")

    api_base_url: str = Field(
        default="https://api.twilio.com/2010-04-01",
        description="Origin of the Twilio REST API, version included; change it only to point at a test stand-in.",
    )
    http_timeout_seconds: float = Field(
        default=30.0, gt=0, description="Longest one call to Twilio may take, in seconds."
    )


@settings_cache
def twilio_settings() -> TwilioSettings:
    return TwilioSettings()


#: The connection's detail that holds the account SID.
ACCOUNT_SID_DETAIL = "account_sid"

#: The field of the connector's way that holds the account's auth token.
AUTH_TOKEN_FIELD = "auth_token"  # noqa: S105 the name of a field, not a secret value


def _account_sid(connection: ResolvedConnection) -> str:
    """The account SID ``connection`` names; a connection that names none, or an empty one, raises."""
    sid = connection.details.get(ACCOUNT_SID_DETAIL)
    if not sid:
        raise ValueError(f"connection {connection.id} names no Twilio account SID")
    return sid


def _auth_token(connection: ResolvedConnection) -> str:
    """The Twilio auth token ``connection`` holds, revealed.

    A connection that holds none, or an empty one, raises, so an empty-password Basic header never
    reaches Twilio.
    """
    token = connection.credential.fields.get(AUTH_TOKEN_FIELD)
    if token is None or not token.get_secret_value():
        raise ValueError(f"connection {connection.id} holds no Twilio auth token")
    return token.get_secret_value()


def _auth_header(connection: ResolvedConnection) -> str:
    """The HTTP Basic ``Authorization`` header value for ``AccountSid:AuthToken``."""
    raw = f"{_account_sid(connection)}:{_auth_token(connection)}".encode()
    return "Basic " + base64.b64encode(raw).decode("ascii")


async def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    data: str | None = None,
) -> tuple[int, dict[str, str], str]:
    """Issue one request through a fresh curl session and return ``(status, lowercased headers, body text)``.

    Redirects are OFF: the request carries ``Authorization: Basic <token>``, and libcurl replays custom
    headers across a redirect hop -- a 302 off Twilio would hand the Basic-auth header to another host.
    """
    session_ctx = tai42_app.clients.client_ctx(CurlClient, session_params={}, fresh=True)
    async with session_ctx as session:
        resp = await session.request(
            url=url,
            method=cast("Any", method),
            headers=headers,
            data=data,
            timeout=twilio_settings().http_timeout_seconds,
            allow_redirects=False,
        )
        resp_headers = {key.lower(): value for key, value in resp.headers.items() if value is not None}
        return resp.status_code, resp_headers, resp.text


async def _account_json(
    connection: ResolvedConnection, method: str, url: str, *, act: str, form: dict[str, str] | None = None
) -> dict[str, Any]:
    """The JSON Twilio answers one request of ``connection``'s account with; ``form`` is sent form-encoded.

    A non-2xx raises loudly naming ``act``, with Twilio's status and body; no header content is ever echoed.
    """
    headers = {"Authorization": _auth_header(connection)}
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    data = urlencode(form) if form is not None else None
    status, _resp_headers, text = await _http_request(method, url, headers=headers, data=data)
    if not 200 <= status < 300:
        raise ValueError(f"Twilio incoming phone number {act} failed: HTTP {status} {text}")
    return json.loads(text)


def _numbers_collection_url(connection: ResolvedConnection) -> str:
    return f"{twilio_settings().api_base_url}/Accounts/{_account_sid(connection)}/IncomingPhoneNumbers.json"


def _number_resource_url(connection: ResolvedConnection, phone_number_sid: str) -> str:
    # ``phone_number_sid`` is caller input; percent-encode the whole segment
    # (``safe=""`` encodes ``/ ? #``) so it cannot escape into a different path.
    base = f"{twilio_settings().api_base_url}/Accounts/{_account_sid(connection)}/IncomingPhoneNumbers"
    return f"{base}/{quote(phone_number_sid, safe='')}.json"


async def list_incoming_phone_numbers(connection: ResolvedConnection) -> list[dict[str, Any]]:
    """GET every IncomingPhoneNumber resource for the connection's account, following the ``next_page_uri`` cursor.

    Follows the cursor to exhaustion. A non-2xx raises loudly, and the loop RAISES at
    ``_LIST_PAGE_CEILING`` pages rather than following a cursor forever.
    """
    url = _numbers_collection_url(connection)
    numbers: list[dict[str, Any]] = []
    pages = 0
    while True:
        if pages >= _LIST_PAGE_CEILING:
            raise ValueError(
                f"Twilio incoming phone number list exceeded its {_LIST_PAGE_CEILING}-page ceiling "
                f"({_LIST_PAGE_CEILING * 50} numbers)"
            )
        payload = await _account_json(connection, "GET", url, act="list")
        pages += 1
        numbers.extend(payload.get("incoming_phone_numbers") or [])
        next_uri = payload.get("next_page_uri")
        if not next_uri:
            break
        # ``next_page_uri`` is host-absolute (``/2010-04-01/...``); resolve it
        # against the current URL to carry the scheme and host forward.
        url = urljoin(url, next_uri)
    return numbers


async def get_incoming_phone_number(connection: ResolvedConnection, phone_number_sid: str) -> dict[str, Any]:
    """GET one IncomingPhoneNumber resource and return its JSON whole.

    A non-2xx raises loudly with Twilio's status and body.
    """
    return await _account_json(connection, "GET", _number_resource_url(connection, phone_number_sid), act="read")


async def update_incoming_phone_number_sms_url(
    connection: ResolvedConnection, phone_number_sid: str, sms_url: str
) -> dict[str, Any]:
    """POST a new ``SmsUrl`` to one IncomingPhoneNumber resource and return its JSON whole.

    A non-2xx raises loudly with Twilio's status and body.
    """
    return await _account_json(
        connection,
        "POST",
        _number_resource_url(connection, phone_number_sid),
        act="update",
        form={"SmsUrl": sms_url},
    )


def webhook_fields(number: dict[str, Any]) -> dict[str, Any]:
    """The part of an IncomingPhoneNumber resource that says where its inbound messages go."""
    return {name: number.get(name) for name in ("sid", "phone_number", "sms_url", "sms_method")}
