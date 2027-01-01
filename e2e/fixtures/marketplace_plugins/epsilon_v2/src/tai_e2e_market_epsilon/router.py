"""The epsilon fixture's HTTP router — the bumped version carrying a new public route.

Registers four routes at import via ``@tai42_app.http.custom_route``, relative to
the item's declared ``e2e-epsilon`` mount base: an authed ``GET /ping``, a public
``GET /open``, an authed ``POST /open`` sharing that path (the per-method pin), and
a public ``GET /probe`` that the prior version did not declare. The auth posture of
each route comes from the ``tai-plugin.yml`` ``public`` flag, not a ``custom_route``
argument.
"""

from __future__ import annotations

import os

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.app.responses import OpaqueJson
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

#: The plugin's caller door: its authed routes.
PLUGIN_DOOR = DoorDeclaration(
    name="plugin:tai42/e2e-epsilon",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner="tai42/e2e-epsilon",
)
register_door(PLUGIN_DOOR)

#: The plugin's public door: its public routes.
PUBLIC_PLUGIN_DOOR = DoorDeclaration(
    name="plugin:tai42/e2e-epsilon:public",
    identity="public",
    thread="none",
    may_start=(),
    studio_page=None,
    owner="tai42/e2e-epsilon",
)
register_door(PUBLIC_PLUGIN_DOOR)


@tai42_app.http.custom_route(
    "/ping",
    door=PLUGIN_DOOR.name,
    methods=["GET"],
    summary="Epsilon fixture ping",
    tags=["e2e-epsilon"],
    response_model=OpaqueJson,
    action="read",
)
async def epsilon_ping(_request: Request) -> Response:
    """Return a fixed marker payload identifying the epsilon fixture router."""
    return JSONResponse({"data": {"epsilon": "pong", "pid": os.getpid()}})


@tai42_app.http.custom_route(
    "/open",
    door=PUBLIC_PLUGIN_DOOR.name,
    methods=["GET"],
    summary="Epsilon fixture public probe",
    tags=["e2e-epsilon"],
    response_model=OpaqueJson,
)
async def epsilon_open(_request: Request) -> Response:
    """Return a fixed marker payload from the fixture's declared-public route."""
    return JSONResponse({"data": {"epsilon": "open", "pid": os.getpid()}})


@tai42_app.http.custom_route(
    "/open",
    door=PLUGIN_DOOR.name,
    methods=["POST"],
    summary="Epsilon fixture authed sibling method",
    tags=["e2e-epsilon"],
    response_model=OpaqueJson,
    action="write",
)
async def epsilon_open_write(_request: Request) -> Response:
    """Return a fixed marker from the authed POST sibling of the public GET /open."""
    return JSONResponse({"data": {"epsilon": "open-write", "pid": os.getpid()}})


@tai42_app.http.custom_route(
    "/probe",
    door=PUBLIC_PLUGIN_DOOR.name,
    methods=["GET"],
    summary="Epsilon fixture second public probe",
    tags=["e2e-epsilon"],
    response_model=OpaqueJson,
)
async def epsilon_probe(_request: Request) -> Response:
    """Return a fixed marker payload from the public route the bumped version adds."""
    return JSONResponse({"data": {"epsilon": "probe", "pid": os.getpid()}})
