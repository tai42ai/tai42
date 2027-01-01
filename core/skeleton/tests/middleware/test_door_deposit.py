"""The HTTP doors' deposit: a request matching a registered route runs under that route's door.

The deposit carries the route's door, no subject, no thread and the request's acting principal as actor;
a tool operation that resolves a body subject deposits again under the same door with that subject.
A request no served route covers deposits nothing. The table is of the route registry's committed
generation, the routes the epoch serves, never of the map of every route the process recorded.
"""

from __future__ import annotations

from collections.abc import Iterator
from importlib import import_module

import pytest
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Router
from starlette.types import Message, Receive, Scope, Send
from tai42_contract.states import StateContext, StateSubject
from tests._route_door import TEST_ROUTES_DOOR
from tests._route_generations import ProbeRoute, commit_generation, record_route

from tai42_skeleton.app.raw_path_route import RawPathRoute
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.app.serving_core import MCP_DOOR, record_streamable_http_surface
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.middleware.door_deposit import (
    ROUTE_DOOR_SCOPE_KEY,
    DoorDepositMiddleware,
    route_door,
)
from tai42_skeleton.states.api_context import api_state_context, entered_door
from tai42_skeleton.states.context import current_state_context


def _scope(path: str, method: str = "GET") -> Scope:
    return {"type": "http", "method": method, "path": path, "root_path": "", "query_string": b"", "headers": []}


async def _receive() -> dict[str, object]:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _send(_message: object) -> None:
    return None


@pytest.fixture
def principal() -> Iterator[str]:
    """Bind the identity the request's entry binds: a key acting as its owner ``alice``."""
    identity = CallerIdentity(user_id="key-1", principal="alice", key_fingerprint="fp-1")
    with execution_identity_scope(identity):
        yield "alice"


async def _deposited(path: str, method: str = "GET") -> StateContext | None:
    seen: list[StateContext | None] = []

    async def inner(_scope: Scope, _receive: Receive, _send: Send) -> None:
        seen.append(current_state_context())

    await DoorDepositMiddleware(inner)(_scope(path, method), _receive, _send)
    [context] = seen
    return context


def test_the_door_table_names_each_route_door() -> None:
    assert route_door(_scope("/api/presets", "GET")) == "api:presets"
    assert route_door(_scope("/health", "GET")) == "health"
    assert route_door(_scope("/api/conversations/r1/messages", "POST")) == "api:conversations-messages"
    assert route_door(_scope("/no-route-here", "DELETE")) is None


async def test_a_request_deposits_its_route_door_with_no_subject_or_thread(principal: str) -> None:
    assert await _deposited("/api/presets") == StateContext(
        door="api:presets", candidates=None, thread=None, actor=principal
    )
    assert current_state_context() is None


async def test_a_request_with_no_principal_deposits_no_actor() -> None:
    assert await _deposited("/health") == StateContext(door="health", candidates=None, thread=None, actor=None)


async def test_a_request_no_route_covers_deposits_nothing(principal: str) -> None:
    assert await _deposited("/no-route-here", "DELETE") is None


async def test_a_tool_operation_deposits_again_under_the_same_door_with_the_body_subject(principal: str) -> None:
    subject = StateSubject(target_kind="tool", target_name="probe", kind="thread", key="t1")
    seen: list[StateContext | None] = []

    async def operation(_scope: Scope, _receive: Receive, _send: Send) -> None:
        with api_state_context(entered_door(), subject, principal):
            seen.append(current_state_context())

    await DoorDepositMiddleware(operation)(_scope("/api/run-tool", "POST"), _receive, _send)
    [context] = seen
    assert context is not None
    assert (context.door, context.thread, context.actor) == ("api:tools", None, principal)
    assert context.candidates is not None
    assert (context.candidates.target_kind, context.candidates.target_name) == ("tool", "probe")
    assert dict(context.candidates.by_kind) == {"thread": "t1"}


@pytest.mark.usefixtures("route_registry_restored")
def test_a_route_the_committed_generation_no_longer_serves_names_no_door() -> None:
    record_route(route_registry, ProbeRoute("/door-probe"))
    assert route_door(_scope("/door-probe", "GET")) == TEST_ROUTES_DOOR.name

    commit_generation(route_registry)

    assert any(meta.path == "/door-probe" for meta in route_registry.routes())
    assert route_door(_scope("/door-probe", "GET")) is None


@pytest.mark.usefixtures("route_registry_restored")
def test_a_mounted_surface_of_the_committed_generation_names_its_door() -> None:
    record_streamable_http_surface("/mcp-probe", stateless=False)
    assert route_door(_scope("/mcp-probe", "POST")) == MCP_DOOR.name

    commit_generation(route_registry)

    assert route_door(_scope("/mcp-probe", "POST")) is None


@pytest.mark.usefixtures("route_registry_restored")
def test_the_studio_catch_all_names_its_door_where_it_is_served_and_none_where_it_is_not() -> None:
    import_module("tai42_skeleton.routers.plugins")  # registers the catch-all whose door is asserted

    assert route_door(_scope("/some/studio/page", "GET")) == "studio"

    commit_generation(route_registry)

    assert route_door(_scope("/some/studio/page", "GET")) is None


@pytest.mark.usefixtures("streamable_http_mounted")
@pytest.mark.parametrize("path", ["/api/no-such-route", "/mcp/no-such-route"])
def test_an_unrouted_control_plane_get_names_no_door_as_the_router_serves_it_no_shell(path: str) -> None:
    import_module("tai42_skeleton.routers.plugins")  # registers the catch-all that must not answer here

    assert route_door(_scope(path, "GET")) is None


def test_the_scope_read_strips_the_root_path_and_names_no_door_without_a_method() -> None:
    mounted = {**_scope("/api/presets"), "path": "/root/api/presets", "root_path": "/root"}
    assert route_door(mounted) == "api:presets"
    assert route_door({"type": "websocket", "path": "/api/presets", "root_path": ""}) is None


@pytest.mark.usefixtures("route_registry_restored")
def test_a_request_scope_is_matched_once_and_keeps_its_door_across_a_commit() -> None:
    record_route(route_registry, ProbeRoute("/door-once"))
    asked = _scope("/door-once")
    assert route_door(asked) == TEST_ROUTES_DOOR.name

    commit_generation(route_registry)

    assert route_door(asked) == TEST_ROUTES_DOOR.name
    assert route_door(_scope("/door-once")) is None


def test_a_scope_with_no_method_carries_no_door() -> None:
    scope: Scope = {"type": "websocket", "path": "/api/presets", "root_path": ""}
    assert route_door(scope) is None
    assert ROUTE_DOOR_SCOPE_KEY in scope
    assert scope[ROUTE_DOOR_SCOPE_KEY] is None


def _raw_target(template: str) -> str:
    """A concrete raw target for a raw-path door's template, its key a slashed one sent as ``%2F``."""
    target = template
    for key in ("key", "user_id", "person", "scope_id", "title", "schedule_name"):
        target = target.replace(f"{{{key}}}", "bridge:r:p%2Fext")
    for name in ("name", "target_kind", "target_name", "kind", "program"):
        target = target.replace(f"{{{name}}}", name)
    return target


async def test_every_raw_path_door_serves_an_encoded_slash_key_under_its_door(principal: str) -> None:
    raw_doors = [meta for meta in route_registry.live_routes() if meta.raw_path_matched]
    assert len(raw_doors) == 35

    async def deposited_door(_request: Request) -> Response:
        context = current_state_context()
        return PlainTextResponse("" if context is None else context.door)

    for meta in raw_doors:
        app = DoorDepositMiddleware(
            Router([RawPathRoute(meta.path, endpoint=deposited_door, methods=list(meta.methods))])
        )
        raw = _raw_target(meta.path)
        [method] = meta.methods
        scope = {**_scope(raw.replace("%2F", "/"), method), "raw_path": raw.encode("ascii")}
        sent: list[Message] = []

        async def send(message: Message, sent: list[Message] = sent) -> None:
            sent.append(message)

        await app(scope, _receive, send)
        body = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
        assert (meta.path, method, body.decode()) == (meta.path, method, meta.door)
