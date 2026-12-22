"""The router item's module: captures its mount base and registers its declared route
at import, exactly as a real login router does.

``MOUNT_BASE`` captures ``mount_base()`` at import — the line that raises when it is
imported with no binding.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_kit.doors import register_door
from tests._route_door import TEST_ROUTES_DOOR

register_door(TEST_ROUTES_DOOR)

MOUNT_BASE = tai42_app.http.mount_base()


@tai42_app.http.custom_route(
    "/session",
    ["POST"],
    door=TEST_ROUTES_DOOR.name,
    summary="login",
    tags=["auth"],
    response_model=None,
    no_body_reason="test fixture",
)
async def session(request: Request) -> Response:
    """The fixture session handler."""
    return JSONResponse({"data": {}})
