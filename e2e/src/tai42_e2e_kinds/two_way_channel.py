"""The fake channel item whose accounts are signed up on the item's own page, or connected by their key.

The page's one button sends the browser to the deployment's callback page with the flow's ``state``, a minted code and
two extras: the account, and its key.
"""

from __future__ import annotations

from html import escape
from typing import ClassVar
from uuid import uuid4

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.conversations import channel_door
from tai42_kit.doors import register_door

from tai42_e2e_fixtures.account_channel import AccountChannel, AccountPost, DoorAnswer, receive_post
from tai42_e2e_fixtures.two_way_steps import ACCOUNT_EXTRA, KEY_EXTRA, TWO_WAY_CONNECTION_STEPS, account_key
from tai42_e2e_kinds.names import (
    TWO_WAY_CHANNEL,
    TWO_WAY_CHANNEL_CONNECTOR,
    TWO_WAY_DEFAULT_CONNECTION_SETTING,
)
from tai42_e2e_kinds.page_door import PAGE_DOOR

register_door(PAGE_DOOR)

_SIGNUP_PAGE = """<!doctype html>
<html lang="en">
<title>Sign up an account</title>
<form method="get" action="{callback_path}">
{values}
<button>Sign up the account</button>
</form>
</html>"""


class TwoWayChannel(AccountChannel):
    """The channel of the accounts connected on either way."""

    connector_id: ClassVar[str] = TWO_WAY_CHANNEL_CONNECTOR
    default_connection_setting: ClassVar[str] = TWO_WAY_DEFAULT_CONNECTION_SETTING


tai42_app.channels.register(TWO_WAY_CHANNEL, TwoWayChannel())
tai42_app.connectors.register_connection_steps(TWO_WAY_CHANNEL_CONNECTOR, TWO_WAY_CONNECTION_STEPS)


@tai42_app.http.custom_route(
    "/inbound",
    door=channel_door(TWO_WAY_CHANNEL),
    methods=["POST"],
    summary="Take a participant's message in on the two-way channel",
    tags=["channels"],
    request_model=AccountPost,
    response_model=DoorAnswer,
    enveloped=False,
)
async def two_way_inbound(request: Request) -> Response:
    """Run the door's steps over one post."""
    return await receive_post(request, channel=TWO_WAY_CHANNEL, connector_id=TWO_WAY_CHANNEL_CONNECTOR)


@tai42_app.http.custom_route(
    "/signup",
    door=PAGE_DOOR.name,
    methods=["GET"],
    summary="The fake service's sign-up page, which ends a connect with the account it signs up",
    tags=["e2e"],
    response_model=None,
    no_body_reason="An HTML page",
    success_media_types={"GET": ("text/html",)},
)
async def signup_page(request: Request) -> Response:
    """The page signing up the account its ``account`` query parameter names, a new one where it names none.

    The service yields the account's first key, or the one ``key`` names: signed up again, an account has a new key."""
    account = request.query_params.get("account") or f"account-{uuid4().hex[:12]}"
    values = {
        "state": request.query_params["state"],
        "code": uuid4().hex,
        ACCOUNT_EXTRA: account,
        KEY_EXTRA: request.query_params.get("key") or account_key(account),
    }
    fields = "\n".join(f'<input type="hidden" name="{name}" value="{escape(value)}">' for name, value in values.items())
    callback_path = escape(tai42_app.http.hosted_ui().oauth_callback_path)
    return HTMLResponse(_SIGNUP_PAGE.format(callback_path=callback_path, values=fields))
