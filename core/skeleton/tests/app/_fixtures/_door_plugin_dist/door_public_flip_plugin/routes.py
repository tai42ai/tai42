"""The route module: a ``caller`` door over a route its spec row declares ``public: true``."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

PLUGIN_DOOR = DoorDeclaration(
    name="plugin:acme/door-public-flip",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner="acme/door-public-flip",
)
register_door(PLUGIN_DOOR)


@tai42_app.http.custom_route(
    "/open",
    methods=["GET"],
    door=PLUGIN_DOOR.name,
    summary="Fixture flipped route",
    tags=["fixture"],
    response_model=None,
    no_body_reason="test fixture: response body not under test",
)
async def open_route(_request: Request) -> Response:
    """The fixture flipped handler."""
    return JSONResponse({"data": {}})
