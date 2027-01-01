"""Every reader that attributes a request to a route names the route the router runs.

The server is the real one: its routes are registered through ``app.http``, its transports and its
sub-MCP mount by the app it builds. The router's own answer is the first route of the built app that
matches the request, and each reader is held to it whatever the order of registration.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from starlette.testclient import TestClient
from tests._route_generations import ProbeRoute, commit_generation
from tests._route_server import SPA, RouteRow, request_scope, route_server, run_by_the_router, served_path

from tai42_skeleton.access_control import role_gate
from tai42_skeleton.access_control.path_canon import canonicalize_path, routed_path
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.app.route_registry.route_matchers import RouteMatcherTable
from tai42_skeleton.app.route_registry.scan import load_all_routes
from tai42_skeleton.app.route_registry.serving_order import ServingTable, in_serving_order
from tai42_skeleton.app.server import TaiMCP

pytestmark = pytest.mark.usefixtures("route_registry_restored")


def _table_answer(method: str, path: str) -> str | None:
    table: RouteMatcherTable[str] = RouteMatcherTable(served_path, route_registry)
    matcher = table.matcher_for(request_scope(method, path))
    return matcher.payload if matcher is not None else None


def _assert_every_reader_names_the_route_that_runs(built: Any, method: str, path: str) -> str | None:
    runs = run_by_the_router(built, method, path)
    routed = routed_path(path)
    assert _table_answer(method, path) == runs
    served = role_gate.resolve_served_surface(routed, method)
    assert (served_path(served) if served is not None else None) == runs
    owner = route_registry.match(routed, method)
    if served is None or served.mounted or served.path == SPA:
        assert owner is None
        assert role_gate.resolve_route_meta(routed, method) is (None if served is None or served.mounted else served)
    else:
        assert owner is served
        assert role_gate.resolve_route_meta(routed, method) is served
    return runs


_OVERLAPS = [
    pytest.param(("GET", "/items/{id}", False), ("GET", "/items/login", True), "/items/login", id="fixed-beside-param"),
    pytest.param(
        ("POST", "/items/{id}/import", False), ("POST", "/items/{id}/{attachment}", True), "/items/7/import", id="tail"
    ),
    pytest.param(("GET", "/{a}/import", False), ("GET", "/items/{b}", True), "/items/import", id="crossing"),
    pytest.param(("GET", "/items/{rest:path}", False), ("GET", "/items/a/b", True), "/items/a/b", id="rest"),
    pytest.param(("GET", "/{any:path}", False), ("GET", "/items/login", True), "/items/login", id="bare-rest"),
]


@pytest.mark.parametrize("swapped", [False, True], ids=["as-listed", "swapped"])
@pytest.mark.parametrize(("one", "other", "path"), _OVERLAPS)
def test_the_first_registered_of_two_overlapping_routes_is_named(
    one: RouteRow, other: RouteRow, path: str, swapped: bool
) -> None:
    rows = (other, one) if swapped else (one, other)
    built = route_server(*rows).http_app()
    runs = run_by_the_router(built, rows[0][0], path)
    assert runs == rows[0][1]
    assert _table_answer(rows[0][0], path) == runs
    served = role_gate.resolve_served_surface(path, rows[0][0])
    assert served is not None
    assert served.path == runs
    # A bare rest-converter owns no path; it must not leave its requests to a later public route either.
    owner = route_registry.match(path, rows[0][0])
    assert (owner.path if owner is not None else _bare_rest(runs)) == runs


def _bare_rest(path: str | None) -> str | None:
    return path if path == "/{any:path}" else None


_TRANSPORTS: list[Any] = [
    pytest.param(lambda server: server.http_app(), [("GET", "/mcp"), ("POST", "/mcp")], id="streamable-http"),
    pytest.param(
        lambda server: server.http_app(stateless_http=True), [("POST", "/mcp"), ("GET", "/mcp")], id="stateless"
    ),
    pytest.param(
        lambda server: server.http_app(transport="sse"), [("GET", "/sse"), ("POST", "/messages/")], id="http_app-sse"
    ),
    pytest.param(lambda server: server.sse_app(), [("GET", "/sse"), ("POST", "/messages/")], id="sse_app"),
]


@pytest.mark.parametrize("spa", [True, False], ids=["studio", "headless"])
@pytest.mark.parametrize(("build", "requests"), _TRANSPORTS)
def test_a_public_page_beside_the_mounts_takes_none_of_their_requests(
    build: Callable[[TaiMCP], Any], requests: list[tuple[str, str]], spa: bool
) -> None:
    built = build(route_server(("GET", "/{page}", True), ("POST", "/{page}", True), spa=spa))
    for method, path in requests:
        _assert_every_reader_names_the_route_that_runs(built, method, path)
    assert _assert_every_reader_names_the_route_that_runs(built, *requests[0]) not in ("/{page}", SPA)
    # The page answers what no transport does, and the sub-MCP mount what no page does.
    assert _assert_every_reader_names_the_route_that_runs(built, "GET", "/about") == "/{page}"
    assert _assert_every_reader_names_the_route_that_runs(built, "GET", "/app/svc/mcp") == "/app"


def test_a_handler_registered_over_the_sub_mcp_mount_answers_before_it() -> None:
    built = route_server(("GET", "/{section}/{page}", True)).http_app()
    assert _assert_every_reader_names_the_route_that_runs(built, "GET", "/app/svc") == "/{section}/{page}"
    assert _assert_every_reader_names_the_route_that_runs(built, "POST", "/app/svc") == "/app"
    assert _assert_every_reader_names_the_route_that_runs(built, "GET", "/a/b/c") == SPA


@pytest.mark.parametrize(
    ("first", "path", "owner"),
    [
        ("/items/{n:int}", "/items/7", "/items/{n:int}"),
        ("/items/{n:int}", "/items/login", "/items/{name}"),
        ("/items/{name}.json", "/items/a.json", "/items/{name}.json"),
        ("/items/{name}.json", "/items/a", "/items/{name}"),
    ],
)
def test_a_route_owns_only_what_its_parameters_admit(first: str, path: str, owner: str) -> None:
    built = route_server(("GET", first, True), ("GET", "/items/{name}", False)).http_app()
    assert run_by_the_router(built, "GET", path) == owner
    assert _table_answer("GET", path) == owner
    matched = route_registry.match(path, "GET")
    assert matched is not None
    assert matched.path == owner


@pytest.mark.parametrize("public_first", [True, False], ids=["public-first", "signed-in-first"])
def test_an_address_registered_twice_is_the_first_routes(public_first: bool) -> None:
    built: Any = route_server(("GET", "/page", public_first), ("GET", "/page", not public_first)).http_app()
    ran = TestClient(built.mcp_lifespan_app.router).get("/page").json()
    assert ran == {"data": "/page", "public": public_first}
    # The marks a served router upgrade sets leave the row its first registration's.
    route_registry.mark_raw_path_matched("/page")
    served = role_gate.resolve_served_surface("/page", "GET")
    assert served is not None
    assert served.raw_path_matched
    assert served.public is public_first
    assert route_registry.match("/page", "GET") is served
    assert [entry.meta for entry in route_registry.api_shape_index()] == [served]


def test_a_new_generation_records_an_address_again() -> None:
    route_server(("GET", "/page", False), spa=False)
    commit_generation(route_registry, ProbeRoute("/page", name="again"))
    served = route_registry.match("/page", "GET")
    assert served is not None
    assert served.name == "again"


@pytest.mark.parametrize("backwards", [False, True], ids=["as-registered", "backwards"])
def test_every_public_route_the_platform_ships_owns_its_own_address(backwards: bool) -> None:
    load_all_routes()
    rows = list(route_registry._routes.values())
    table = ServingTable(in_serving_order(reversed(rows) if backwards else rows), route_registry)
    public = [meta for meta in rows if meta.public and meta.path != SPA]
    assert public
    for meta in public:
        concrete = canonicalize_path("/".join("seg" if part.startswith("{") else part for part in meta.path.split("/")))
        for method in meta.methods:
            assert table.answering(concrete, method) is meta
