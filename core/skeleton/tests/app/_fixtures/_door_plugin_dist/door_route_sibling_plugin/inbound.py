"""The route sibling: declares the plugin's door and registers its route at import."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

PLUGIN_DOOR = DoorDeclaration(
    name="plugin:acme/door-route-sibling",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner="acme/door-route-sibling",
)
register_door(PLUGIN_DOOR)


@tai42_app.http.custom_route(
    "/inbound",
    methods=["POST"],
    door=PLUGIN_DOOR.name,
    action="write",
    summary="Fixture sibling route",
    tags=["fixture"],
    response_model=None,
    no_body_reason="test fixture: response body not under test",
)
async def inbound(_request: Request) -> Response:
    """The fixture sibling handler."""
    return JSONResponse({"data": {}})
