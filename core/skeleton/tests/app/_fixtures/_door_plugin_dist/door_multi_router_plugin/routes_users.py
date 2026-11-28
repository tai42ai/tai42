"""The plugin's ``users`` route module: registers the plugin's door, then its route."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_kit.doors import register_door

from door_multi_router_plugin.door import PLUGIN_DOOR

register_door(PLUGIN_DOOR)


@tai42_app.http.custom_route(
    "/me",
    methods=["GET"],
    door=PLUGIN_DOOR.name,
    action="read",
    summary="Fixture users route",
    tags=["fixture"],
    response_model=None,
    no_body_reason="test fixture: response body not under test",
)
async def users(_request: Request) -> Response:
    """The fixture users handler."""
    return JSONResponse({"data": {}})
