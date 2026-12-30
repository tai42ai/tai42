"""The fake channel item whose connector is connected on the item's own page, or by a form.

The page stands for a service's: it asks which account to connect, and ends the flow with the account its
``account`` query parameter names as the code.
"""

from __future__ import annotations

from html import escape
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from tai42_contract.app import tai42_app
from tai42_kit.doors import register_door
from tai42_skeleton.connectors.oauth.redirect import callback_uri

from tai42_e2e_fixtures.connection_steps import CONNECTION_STEPS
from tai42_e2e_kinds.names import EXTERNAL_CONNECTOR
from tai42_e2e_kinds.page_door import PAGE_DOOR

register_door(PAGE_DOOR)

#: The page as a person opens it: the account typed comes back to it beside the flow's ``state``.
_ACCOUNT_PAGE = """<!doctype html>
<html lang="en">
<title>Connect an account</title>
<form method="get">
<input type="hidden" name="state" value="{state}">
<label>Account <input name="account" required></label>
<button>Connect the account</button>
</form>
</html>"""

tai42_app.connectors.register_connection_steps(EXTERNAL_CONNECTOR, CONNECTION_STEPS)


@tai42_app.http.custom_route(
    "/connect",
    door=PAGE_DOOR.name,
    methods=["GET"],
    summary="The fake service's page, which ends a connect with the account it is told",
    tags=["e2e"],
    response_model=None,
    no_body_reason="An HTML page, or a redirect to the deployment's callback page",
)
async def connect_page(request: Request) -> Response:
    """Ask the account; told one, redirect to the callback page of the origin the page is served at, with the
    flow's ``state`` and the account."""
    state, account = request.query_params["state"], request.query_params.get("account")
    if account is None:
        return HTMLResponse(_ACCOUNT_PAGE.format(state=escape(state)))
    query = urlencode({"state": state, "code": account})
    return RedirectResponse(f"{callback_uri(str(request.base_url).rstrip('/'))}?{query}", status_code=302)
