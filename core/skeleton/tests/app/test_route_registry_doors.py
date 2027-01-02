"""A route is registered under one door the registry holds, its publicness agreeing with the door's identity.

The door is a required argument of the registration; a door the generation under construction does
not hold is refused there, and so is a public route under a ``caller`` door or an authenticated route
under a ``public`` door, the route and the door named. A door of any other identity takes either.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.doors import DoorDeclaration, DoorIdentity
from tai42_kit import doors

from tai42_skeleton.app.route_registry.metadata import RouteDoorError
from tai42_skeleton.app.route_registry.registry import RouteRegistry

_PATH = "/door-probe/item"


async def _handler(_request: Request) -> Response:
    """A plain read."""
    return JSONResponse({"data": {}})


def _declare(name: str, identity: DoorIdentity) -> None:
    doors.register_door(DoorDeclaration(name=name, identity=identity, thread="none", owner="door_probe.routes"))


@pytest.fixture(autouse=True)
def _probe_doors() -> Iterator[None]:
    """A staged generation holding one door of each identity the check reads, dropped after the test."""
    doors.begin_staging()
    _declare("probe-caller", "caller")
    _declare("probe-public", "public")
    _declare("probe-record", "record")
    yield
    doors.abort_staging()


def _record(registry: RouteRegistry, **overrides: Any) -> None:
    fields: dict[str, Any] = {
        "path": _PATH,
        "methods": ["GET"],
        "name": None,
        "handler": _handler,
        "summary": "Probe route",
        "tags": ["probe"],
        "authed": True,
        "request_model": None,
        "response_model": None,
        "no_body_reason": "test fixture: response body not under test",
        "action": "read",
    }
    fields.update(overrides)
    registry.record(**fields)


def test_a_route_with_no_door_fails_at_registration() -> None:
    with pytest.raises(TypeError, match="door"):
        _record(RouteRegistry())


def test_a_route_naming_an_undeclared_door_is_refused() -> None:
    registry = RouteRegistry()
    with pytest.raises(RouteDoorError, match=r"GET /door-probe/item names door 'probe-absent'"):
        _record(registry, door="probe-absent")
    assert registry.routes() == []


def test_a_public_route_under_a_caller_door_is_refused() -> None:
    registry = RouteRegistry()
    with pytest.raises(RouteDoorError, match=r"GET /door-probe/item is public but its door 'probe-caller'"):
        _record(registry, door="probe-caller", authed=False, public=True, action=None)
    assert registry.routes() == []


def test_an_authenticated_route_under_a_public_door_is_refused() -> None:
    registry = RouteRegistry()
    with pytest.raises(RouteDoorError, match=r"GET /door-probe/item is authenticated but its door 'probe-public'"):
        _record(registry, door="probe-public")
    assert registry.routes() == []


@pytest.mark.parametrize(("authed", "action"), [(True, "read"), (False, None)], ids=["authenticated", "public"])
def test_a_record_door_takes_an_authenticated_and_a_public_route(authed: bool, action: str | None) -> None:
    registry = RouteRegistry()
    _record(registry, door="probe-record", authed=authed, public=not authed, action=action)
    meta = registry.match(_PATH, "GET")
    assert meta is not None
    assert (meta.door, meta.authed) == ("probe-record", authed)


def test_a_route_matching_its_door_is_registered_under_it() -> None:
    registry = RouteRegistry()
    _record(registry, door="probe-caller")
    _record(registry, path="/door-probe/open", door="probe-public", authed=False, public=True, action=None)
    assert {(meta.path, meta.door) for meta in registry.routes()} == {
        (_PATH, "probe-caller"),
        ("/door-probe/open", "probe-public"),
    }


def _mount(registry: RouteRegistry, door: str) -> None:
    registry.record_mounted(
        path="/door-probe/mcp",
        methods=["GET", "POST"],
        name="probe-mount",
        door=door,
        summary="s",
        ahead_of_handlers=True,
    )


def test_a_mount_with_no_door_fails_at_registration() -> None:
    registry = RouteRegistry()
    with pytest.raises(TypeError, match="door"):
        registry.record_mounted(  # pyright: ignore[reportCallIssue] - the refusal of a mount naming no door is what is tested
            path="/door-probe/mcp", methods=["GET"], name="probe-mount", summary="s", ahead_of_handlers=True
        )


def test_a_mount_naming_an_undeclared_door_is_refused() -> None:
    registry = RouteRegistry()
    with pytest.raises(RouteDoorError, match=r"GET/POST /door-probe/mcp names door 'probe-absent'"):
        _mount(registry, "probe-absent")
    assert registry.routes() == []


def test_a_mount_under_a_public_door_is_refused() -> None:
    registry = RouteRegistry()
    with pytest.raises(RouteDoorError, match=r"GET/POST /door-probe/mcp is authenticated but its door 'probe-public'"):
        _mount(registry, "probe-public")
    assert registry.routes() == []


@pytest.mark.parametrize("door", ["probe-caller", "probe-record"])
def test_a_mount_under_a_caller_or_record_door_is_recorded(door: str) -> None:
    registry = RouteRegistry()
    _mount(registry, door)
    [meta] = registry.routes()
    assert (meta.path, meta.door, meta.mounted) == ("/door-probe/mcp", door, True)
