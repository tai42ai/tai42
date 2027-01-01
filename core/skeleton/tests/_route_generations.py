"""Record handler routes into a route registry's generations: the staged and committed surfaces of a reload."""

from __future__ import annotations

from dataclasses import dataclass

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton.app.route_registry.metadata import CORE_OWNER, RouteOwner
from tai42_skeleton.app.route_registry.registry import RouteRegistry
from tai42_skeleton.app.route_registry.route_action import RouteAction


async def _probe_handler(request: Request) -> Response:
    """A plain handler."""
    return JSONResponse({"data": {}})


@dataclass(frozen=True)
class ProbeRoute:
    """One handler route a test records: an authenticated ``read`` GET unless it says otherwise."""

    path: str
    methods: tuple[str, ...] = ("GET",)
    name: str | None = None
    tags: tuple[str, ...] = ("t",)
    action: RouteAction = "read"
    self_service: bool = False
    owner: RouteOwner = CORE_OWNER


def record_route(registry: RouteRegistry, route: ProbeRoute) -> None:
    """Record ``route`` into ``registry``: its dedup map and the generation being built."""
    registry.record(
        path=route.path,
        methods=list(route.methods),
        name=route.name,
        handler=_probe_handler,
        summary="s",
        tags=list(route.tags),
        authed=True,
        action=route.action,
        self_service=route.self_service,
        request_model=None,
        response_model=None,
        no_body_reason="test fixture: response body not under test",
        owner=route.owner,
        door=TEST_ROUTES_DOOR.name,
    )


def stage_generation(registry: RouteRegistry, *routes: ProbeRoute) -> None:
    """Open a staged generation that records ``routes`` alone, left uncommitted."""
    registry.begin_staging()
    registry.reset_generation()
    for route in routes:
        record_route(registry, route)


def commit_generation(registry: RouteRegistry, *routes: ProbeRoute) -> None:
    """Build and commit a generation that records ``routes`` alone."""
    stage_generation(registry, *routes)
    registry.commit_staging()
