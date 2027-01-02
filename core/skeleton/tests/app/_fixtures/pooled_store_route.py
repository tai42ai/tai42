"""A route that leases the pooled Redis client once a reload has advanced the client epoch.

Imported by a served manifest's ``routers_modules``. A request to it is admitted by the
generation serving it and waits until a reload advances the epoch, so its lease opens a
connection in the NEXT epoch's pool: the connection outlives the generation that served
the request.
"""

from __future__ import annotations

import os

from starlette.requests import Request
from starlette.responses import JSONResponse
from tai42_contract.app import tai42_app
from tai42_kit.client_epoch import current_client_epoch
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.doors import register_door
from tai42_kit.time_testing import poll_until
from tests._route_door import TEST_ROUTES_DOOR

from .pooled_store_names import POOLED_STORE_PATH, POOLED_STORE_URL_ENV

register_door(TEST_ROUTES_DOOR)


@tai42_app.http.custom_route(
    POOLED_STORE_PATH,
    methods=["GET"],
    summary="Lease the pooled Redis client after the next reload.",
    tags=["test"],
    response_model=None,
    no_body_reason="test fixture: response body not under test",
    authed=False,
    door=TEST_ROUTES_DOOR.name,
)
async def pooled_store_probe(_request: Request) -> JSONResponse:
    admitted_epoch = current_client_epoch()
    await poll_until(lambda: current_client_epoch() != admitted_epoch)
    async with client_ctx(RedisClient, url=os.environ[POOLED_STORE_URL_ENV]) as redis:
        pong = await redis.ping()
    return JSONResponse({"admitted_epoch": admitted_epoch, "pong": bool(pong)})
