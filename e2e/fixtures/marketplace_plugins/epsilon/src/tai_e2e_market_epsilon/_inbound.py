"""The epsilon fixture's route registrations — the route-carrying SIBLING.

The manifest leaf ``tai_e2e_market_epsilon.router`` registers by importing THIS
module, so the ``@tai42_app.http.custom_route`` decorators fire purely as an import
side-effect of a SIBLING (the web/whatsapp/slack channel shape), not from the leaf
itself. This is what makes an in-process config reload exercise the sibling re-fire:
re-importing only the leaf leaves this module cached, so the reload must pop+reimport
this sibling under the router's binding to re-register the routes.

Three routes relative to the item's declared ``e2e-epsilon`` mount base: an authed
``GET /ping``, a public ``GET /open``, and an authed ``POST /open`` sharing the
public route's path (the per-method pin). The auth posture of each route comes from
the ``tai-plugin.yml`` ``public`` flag, not a ``custom_route`` argument.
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
