"""A request is signed in, levelled and fenced by the route the router runs for its path as sent.

The router tells ``/x`` from ``/x/``; each reader is held to the built app's own router over pairs of
routes registered in both orders. A stored row stands for both forms of its address.
"""

from __future__ import annotations

from typing import Any

import pytest
from starlette.testclient import TestClient
from tests._route_server import (
    SPA,
    RouteRow,
    answered_by_the_router,
    route_server,
    run_by_the_router,
    served_path,
)

from tai42_skeleton.access_control import role_gate
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.access_control.startup import check_fenced_routes_resolvable
from tai42_skeleton.access_control.verifier import AccessControlVerifier, url_is_declared_public
from tai42_skeleton.app.route_registry.registry import route_registry

from .conftest import FakeAccessControlPg, FakeRedis, install_access_control_stores

pytestmark = pytest.mark.usefixtures("route_registry_restored", "bound_app")


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> FakeAccessControlPg:
    """An empty policy and route store."""
    pg = FakeAccessControlPg()
    install_access_control_stores(monkeypatch, pg, FakeRedis())
    return pg


def _visitor(built: Any) -> TestClient:
    """An unauthenticated client of the built app, its access-control stack included."""
    return TestClient(built.mcp_lifespan_app, raise_server_exceptions=False, follow_redirects=False)


_PAIRS = [
    ("/files/{rest:path}", "/files"),
    ("/files/{rest:path}", "/files/"),
    ("/files/", "/files"),
    ("/files/{n:int}", "/files/{rest:path}"),
    ("/files/{n:int}/", "/files/{name}"),
    ("/files/{name}", "/files/{name}/{rest:path}"),
]
_ASKED = ["/files", "/files/", "/files/7", "/files/7/", "/files/a", "/files/a/", "/files/a/b", "/files/a/b/"]


@pytest.mark.parametrize("swapped", [False, True], ids=["as-listed", "swapped"])
@pytest.mark.parametrize("base", ["", "/api"], ids=["page", "api"])
@pytest.mark.parametrize("spa", [True, False], ids=["studio", "headless"])
@pytest.mark.parametrize(("one", "other"), _PAIRS)
async def test_every_reader_names_the_route_the_router_answers_with(
    stores: FakeAccessControlPg, one: str, other: str, base: str, spa: bool, swapped: bool
) -> None:
    rows: list[RouteRow] = [("GET", f"{base}{one}", True), ("GET", f"{base}{other}", False)]
    built = route_server(*(reversed(rows) if swapped else rows), spa=spa).http_app()
    settings = AccessControlSettings()
    verifier = AccessControlVerifier(settings, providers=[])
    public = {f"{base}{one}", SPA}
    for asked in _ASKED:
        path = f"{base}{asked}"
        answers = await answered_by_the_router(built, "GET", path)
        served = role_gate.resolve_served_surface(path, "GET")
        assert (served.path if served is not None else None) == answers, path
        assert role_gate.resolve_route_meta(path, "GET") is served, path
        assert route_registry.match(path, "GET") is (None if answers == SPA else served), path
        if answers is not None:
            ids = await verifier.resolve_resource_ids(path, "GET")
            assert (ids == [settings.public_resource_id]) is (answers in public), path


@pytest.mark.parametrize("spa", [True, False], ids=["studio", "headless"])
@pytest.mark.parametrize("transport", ["http", "sse"])
async def test_every_reader_names_a_mount_where_the_router_does(
    stores: FakeAccessControlPg, transport: Any, spa: bool
) -> None:
    built = route_server(("GET", "/{page}", True), spa=spa).http_app(transport=transport)
    paths = ["/app", "/app/", "/app/svc", "/app/svc/", "/mcp", "/mcp/", "/sse", "/sse/", "/messages", "/messages/"]
    for path in paths:
        for method in ("GET", "POST"):
            answers = await answered_by_the_router(built, method, path)
            if answers is None:
                # The router refuses the method and runs nothing.
                continue
            served = role_gate.resolve_served_surface(path, method)
            assert (served_path(served) if served is not None else None) == answers, (method, path)
            handler = None if served is None or served.mounted else served
            assert role_gate.resolve_route_meta(path, method) is handler, (method, path)


@pytest.mark.parametrize("swapped", [False, True], ids=["tail-first", "base-first"])
@pytest.mark.parametrize("tail_public", [True, False], ids=["public-tail", "public-base"])
def test_a_visitor_reaches_the_public_route_of_a_pair_alone(
    stores: FakeAccessControlPg, tail_public: bool, swapped: bool
) -> None:
    rows: list[RouteRow] = [("GET", "/api/files/{rest:path}", tail_public), ("GET", "/api/files", not tail_public)]
    client = _visitor(route_server(*(reversed(rows) if swapped else rows)).http_app())
    base, tail = client.get("/api/files"), client.get("/api/files/")
    opened, closed = (tail, base) if tail_public else (base, tail)
    assert closed.status_code == 401
    assert opened.status_code == 200
    assert opened.json()["data"] == ("/api/files/{rest:path}" if tail_public else "/api/files")


def test_the_bare_address_of_the_sub_mcp_mount_is_the_studio_page(stores: FakeAccessControlPg) -> None:
    client = _visitor(route_server().http_app())
    page = client.get("/app")
    assert (page.status_code, page.json()["data"]) == (200, SPA)
    assert client.get("/app/").status_code == 401


def test_a_visitor_is_still_redirected_to_a_public_route(stores: FakeAccessControlPg) -> None:
    client = _visitor(route_server(("POST", "/api/hook", True), ("POST", "/api/closed", False)).http_app())
    redirected = client.post("/api/hook/")
    assert redirected.status_code == 307
    assert redirected.headers["location"].endswith("/api/hook")
    assert client.post("/api/closed/").status_code == 401


@pytest.mark.parametrize("swapped", [False, True], ids=["tail-first", "base-first"])
async def test_an_administrators_route_at_the_base_of_a_tail_starts(swapped: bool) -> None:
    from tests._route_generations import ProbeRoute, commit_generation

    rows = [ProbeRoute("/api/probe/{name:path}"), ProbeRoute("/api/probe", action="fenced")]
    commit_generation(route_registry, *(reversed(rows) if swapped else rows))
    await check_fenced_routes_resolvable()
    commit_generation(route_registry, ProbeRoute("/api/probe/", action="fenced"), ProbeRoute("/api/{rest:path}"))
    await check_fenced_routes_resolvable()


async def test_a_stored_row_guards_both_forms_of_its_address(stores: FakeAccessControlPg) -> None:
    route_server(("GET", "/api/files/{rest:path}", False), ("GET", "/api/files", False)).http_app()
    stores.add_route("/api/files", "files")
    stores.add_route("/api/files-tpl", "matched", r"^/api/files$")
    verifier = AccessControlVerifier(AccessControlSettings(), providers=[])
    for path in ("/api/files", "/api/files/"):
        assert sorted(await verifier.resolve_resource_ids(path, "GET")) == ["files", "matched"], path


def test_a_url_is_public_by_its_route_or_where_none_is_there_by_the_tails() -> None:
    settings = AccessControlSettings()
    route_server(("GET", "/api/files/{rest:path}", True)).http_app()
    assert url_is_declared_public("/api/files", settings)
    route_server(("GET", "/api/files/{rest:path}", True), ("GET", "/api/files", False)).http_app()
    assert not url_is_declared_public("/api/files", settings)
    assert run_by_the_router(route_server(("GET", "/docs/{rest:path}", True)).http_app(), "GET", "/docs") == SPA
    assert url_is_declared_public("/docs", settings)
