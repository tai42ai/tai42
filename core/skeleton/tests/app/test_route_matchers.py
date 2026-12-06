"""The shared route matcher table the app-level middlewares build on: the projection-driven
compile + specificity ordering (:func:`build_route_matchers`) and the registry-version memo
(:class:`RouteMatcherTable`) over the committed generation, and its control-plane exclusion."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, cast

from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton.app.route_registry import RouteMetadata, build_route_matchers
from tai42_skeleton.app.route_registry.route_matchers import RouteMatcherTable


def _meta(path: str, methods: list[str], *, max_body_bytes: int | None = None) -> RouteMetadata:
    """One registry entry with only the fields the matcher table reads carrying meaning."""
    return RouteMetadata(
        path=path,
        methods=tuple(sorted(m.upper() for m in methods)),
        name=path,
        summary="s",
        description="",
        tags=("t",),
        authed=False,
        request_model=None,
        response_model=None,
        reload_gated=False,
        holds_writer_exit=False,
        answers_leaving=False,
        reads_body=False,
        error_statuses=(),
        success_status=200,
        additional_success_statuses=(),
        success_media_types={},
        action="read",
        max_body_bytes=max_body_bytes,
        door=TEST_ROUTES_DOOR.name,
    )


def test_build_skips_routes_the_projection_rejects():
    # A projection returning None drops the route; only the two declaring a bound survive.
    routes = [
        _meta("/a", ["POST"], max_body_bytes=10),
        _meta("/b", ["POST"]),  # declares none -> skipped
        _meta("/c", ["POST"], max_body_bytes=20),
    ]
    table = build_route_matchers(routes, lambda meta: meta.max_body_bytes)
    assert [matcher.payload for matcher in table] == [10, 20]  # /b absent


def test_build_orders_most_specific_first_and_folds_head_into_get():
    routes = [
        _meta("/{spa_path:path}", ["GET"]),  # catch-all, shortest static prefix
        _meta("/api/uploads", ["GET"]),  # longest static prefix
        _meta("/api/{name}", ["GET"]),  # mid
    ]
    table = build_route_matchers(routes, lambda meta: meta.path)
    assert [matcher.payload for matcher in table] == ["/api/uploads", "/api/{name}", "/{spa_path:path}"]
    # HEAD is answerable from a GET route, so the matcher carries it too.
    assert "HEAD" in table[0].methods


class _Registry:
    """A stand-in registry: its served routes, its version, and the control plane its router holds."""

    def __init__(self, routes: list[RouteMetadata], *, version: int = 1) -> None:
        self.routes = routes
        self.version = version
        self.listed: list[int] = []

    def live_routes(self) -> list[RouteMetadata]:
        self.listed.append(self.version)
        return self.routes

    def under_control_plane(self, path: str) -> bool:
        return path == "/api" or path.startswith("/api/")


def _table(registry: _Registry) -> RouteMatcherTable[str]:
    return RouteMatcherTable(lambda meta: meta.path, cast(Any, registry))


def test_matcher_for_matches_the_most_specific_and_respects_method():
    table = _table(_Registry([_meta("/{spa_path:path}", ["GET"]), _meta("/api/uploads", ["POST"])]))
    # POST /api/uploads matches the concrete route, not the catch-all (which is GET-only anyway).
    post = table.matcher_for("POST", "/api/uploads")
    assert post is not None
    assert post.payload == "/api/uploads"
    # GET /api/uploads has no matching route (uploads is POST-only), so the catch-all takes it.
    get = table.matcher_for("GET", "/api/uploads")
    assert get is not None
    assert get.payload == "/{spa_path:path}"
    # A method no route answers matches nothing.
    assert table.matcher_for("DELETE", "/api/uploads") is None


def test_a_route_held_out_of_the_control_plane_covers_no_control_plane_path():
    catch_all = replace(_meta("/{spa_path:path}", ["GET"]), control_plane_excluded=True)
    table = _table(_Registry([catch_all]))
    assert table.matcher_for("GET", "/api/anything") is None
    matched = table.matcher_for("GET", "/a/studio/page")
    assert matched is not None
    assert matched.payload == "/{spa_path:path}"


def test_the_table_is_stamped_with_the_pre_build_registry_version():
    # The version is read BEFORE the table compiles, so the memo can only ever UNDER-claim: a
    # route recorded while the table compiles (an epoch build records on its own thread) leaves
    # the stored version behind the registry's, and the next lookup rebuilds.
    class _Racing(_Registry):
        def live_routes(self) -> list[RouteMetadata]:
            listed = super().live_routes()
            self.version += 1  # a route recorded while this build is compiling
            return listed

    registry = _Racing([_meta("/health", ["GET"])])
    table = _table(registry)

    table.matcher_for("GET", "/health")
    assert table._memo is not None
    assert table._memo[0] == 1  # the PRE-build version, never the post-build 2
    table.matcher_for("GET", "/health")
    assert registry.listed == [1, 2]


def test_reset_forces_a_recompile():
    registry = _Registry([_meta("/health", ["GET"])])
    table = _table(registry)
    table.matcher_for("GET", "/health")
    table.matcher_for("GET", "/health")  # same version -> memo hit, no rebuild
    assert len(registry.listed) == 1
    table.reset()
    table.matcher_for("GET", "/health")  # reset dropped the memo -> rebuild
    assert len(registry.listed) == 2
