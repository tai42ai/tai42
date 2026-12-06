"""The route registry's two records: the dedup map of every route the process recorded, and the staged
generation of the routes one epoch serves — its served rows, its ownership shape index and its control-plane
transport — promoted per epoch."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton.app.route_registry import CORE_OWNER, MOUNT_METHODS, RouteOwner, RouteRegistry

_PLUGIN = RouteOwner(kind="plugin", owner_ref="acme/one", item_name="relay")


async def _handler(request: Request) -> Response:
    """A plain handler."""
    return JSONResponse({"data": {}})


def _record(registry: RouteRegistry, path: str, owner: RouteOwner = CORE_OWNER) -> None:
    registry.record(
        path=path,
        methods=["GET"],
        name=None,
        handler=_handler,
        summary="s",
        tags=["t"],
        authed=True,
        action="read",
        request_model=None,
        response_model=None,
        no_body_reason="test fixture: response body not under test",
        owner=owner,
        door=TEST_ROUTES_DOOR.name,
    )


def _mount(registry: RouteRegistry, path: str, *, control_plane: bool = False) -> None:
    registry.record_mounted(
        path=path,
        methods=MOUNT_METHODS,
        name="probe_mount",
        summary="probe mount",
        door=TEST_ROUTES_DOOR.name,
        control_plane=control_plane,
    )


def _rebuilt(registry: RouteRegistry, *paths: str) -> None:
    """Build and commit a generation that records ``paths`` alone."""
    registry.begin_staging()
    registry.reset_generation()
    for path in paths:
        _record(registry, path)
    registry.commit_staging()


def _live_paths(registry: RouteRegistry) -> list[str]:
    return [meta.path for meta in registry.live_routes()]


def test_a_generation_that_does_not_record_a_route_leaves_it_out_of_the_served_rows_and_the_match() -> None:
    registry = RouteRegistry()
    _record(registry, "/kept")
    _record(registry, "/dropped")

    _rebuilt(registry, "/kept")

    assert _live_paths(registry) == ["/kept"]
    assert registry.match("/dropped", "GET") is None
    assert {meta.path for meta in registry.routes()} == {"/kept", "/dropped"}


def test_a_mounted_row_is_served_and_owns_no_shape_and_a_new_mount_of_another_path_replaces_it() -> None:
    registry = RouteRegistry()
    _mount(registry, "/old-mount/{path:path}")

    assert _live_paths(registry) == ["/old-mount/{path:path}"]
    assert registry.match("/old-mount/x", "GET") is None
    assert registry.api_shape_index() == []

    registry.begin_staging()
    _mount(registry, "/new-mount/{path:path}")
    registry.commit_staging()

    assert _live_paths(registry) == ["/new-mount/{path:path}"]
    assert {meta.path for meta in registry.routes()} == {"/old-mount/{path:path}", "/new-mount/{path:path}"}


def test_the_fallback_catch_all_is_served_and_owns_no_shape() -> None:
    registry = RouteRegistry()
    _record(registry, "/{spa_path:path}")

    assert _live_paths(registry) == ["/{spa_path:path}"]
    assert registry.match("/any/page", "GET") is None
    assert registry.api_shape_index() == []


def test_the_control_plane_transport_is_the_committed_generation_s() -> None:
    registry = RouteRegistry()
    _mount(registry, "/rpc", control_plane=True)
    assert registry.control_plane_prefixes() == ("/api", "/rpc")

    registry.begin_staging()
    _mount(registry, "/rpc-next", control_plane=True)
    assert registry.control_plane_prefixes() == ("/api", "/rpc")
    registry.commit_staging()
    assert registry.control_plane_prefixes() == ("/api", "/rpc-next")
    assert registry.under_control_plane("/rpc-next/x")
    assert not registry.under_control_plane("/rpc/x")

    _rebuilt(registry)
    assert registry.control_plane_prefixes() == ("/api",)


def test_a_rollback_drops_the_owner_from_the_generation_under_construction() -> None:
    registry = RouteRegistry()
    registry.begin_staging()
    _record(registry, "/core-route")
    _record(registry, "/plugin-route", owner=_PLUGIN)

    registry.rollback_owner(_PLUGIN)

    assert [meta.path for meta in registry.pending_routes()] == ["/core-route"]
    assert [entry.meta.path for entry in registry._generation.write_target().shapes] == ["/core-route"]


def test_an_aborted_build_leaves_the_committed_generation_and_a_commit_bumps_the_version() -> None:
    registry = RouteRegistry()
    _record(registry, "/live")
    registry.begin_staging()
    registry.reset_generation()
    _record(registry, "/staged")
    assert _live_paths(registry) == ["/live"]
    assert [meta.path for meta in registry.pending_routes()] == ["/staged"]
    registry.abort_staging()
    assert _live_paths(registry) == ["/live"]

    version = registry.version
    registry.begin_staging()
    registry.commit_staging()
    assert registry.version > version


def test_a_raw_path_mark_is_seen_through_the_served_rows_and_the_match_alike() -> None:
    registry = RouteRegistry()
    _record(registry, "/records/{key}")

    registry.mark_raw_path_matched("/records")

    (served,) = registry.live_routes()
    matched = registry.match("/records/k", "GET")
    assert served.raw_path_matched
    assert matched is served


def test_a_control_plane_exclusion_mark_is_seen_through_the_served_rows_and_the_map_alike() -> None:
    registry = RouteRegistry()
    _record(registry, "/{spa_path:path}")

    registry.mark_control_plane_excluded("/{spa_path:path}")

    (served,) = registry.live_routes()
    (mapped,) = registry.routes()
    assert served.control_plane_excluded
    assert mapped is served
