"""The shared route matcher table the app-level middlewares build on: the projection-driven
compile + specificity ordering (:func:`build_route_matchers`), the per-request lookup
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


def _capped(*routes: RouteMetadata) -> RouteMatcherTable[int]:
    """The table of the routes declaring a bound, as the body cap builds it."""
    return RouteMatcherTable(lambda meta: meta.max_body_bytes, cast(Any, _Registry(list(routes))))


def _bound_on(table: RouteMatcherTable[int], path: str, method: str = "POST") -> int | None:
    matched = table.matcher_for(_scope(method, path))
    return None if matched is None else matched.payload


def test_a_skipped_narrower_route_keeps_its_requests_from_the_wider_route():
    table = _capped(
        _meta("/items/{id}/import", ["POST"]),
        _meta("/items/{id}/{attachment}", ["POST"], max_body_bytes=10),
    )
    assert _bound_on(table, "/items/7/import") is None
    assert _bound_on(table, "/items/7/photo") == 10


def test_a_narrower_accepted_route_answers_beside_a_skipped_wider_one():
    table = _capped(
        _meta("/items/{id}/import", ["POST"], max_body_bytes=10),
        _meta("/items/{id}/{attachment}", ["POST"]),
    )
    assert _bound_on(table, "/items/7/import") == 10
    assert _bound_on(table, "/items/7/photo") is None


def test_a_skipped_route_of_another_method_takes_nothing_from_the_wider_route():
    table = _capped(
        _meta("/items/{id}/import", ["GET"]),
        _meta("/items/{id}/{attachment}", ["POST"], max_body_bytes=10),
    )
    assert _bound_on(table, "/items/7/import") == 10


def test_a_skipped_route_that_is_not_strictly_narrower_takes_nothing():
    # The same paths under other names, and two routes that each match paths the other does not.
    same = _capped(_meta("/items/{key}", ["POST"]), _meta("/items/{id}", ["POST"], max_body_bytes=10))
    assert _bound_on(same, "/items/7") == 10
    crossing = _capped(_meta("/{a}/import", ["POST"]), _meta("/items/{b}", ["POST"], max_body_bytes=10))
    assert _bound_on(crossing, "/items/import") == 10


def test_the_narrower_of_two_parameter_types_is_told_apart():
    table = _capped(_meta("/items/{id:int}", ["POST"]), _meta("/items/{rest:path}", ["POST"], max_body_bytes=10))
    assert _bound_on(table, "/items/7") is None
    assert _bound_on(table, "/items/a/b") == 10
    wider = _capped(_meta("/items/{rest:path}", ["POST"]), _meta("/items/{id:int}", ["POST"], max_body_bytes=10))
    assert _bound_on(wider, "/items/7") == 10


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

    def __init__(self, routes: list[RouteMetadata]) -> None:
        self.routes = routes
        self.version = 1

    def live_routes(self) -> list[RouteMetadata]:
        return self.routes

    def holds_out(self, path: str, *, control_plane_excluded: bool) -> bool:
        return control_plane_excluded and (path == "/api" or path.startswith("/api/"))


def _scope(method: str, path: str, raw_path: str | None = None) -> dict[str, Any]:
    scope: dict[str, Any] = {"type": "http", "method": method, "path": path, "root_path": ""}
    if raw_path is not None:
        scope["raw_path"] = raw_path.encode("ascii")
    return scope


def _table(registry: _Registry) -> RouteMatcherTable[str]:
    return RouteMatcherTable(lambda meta: meta.path, cast(Any, registry))


def test_matcher_for_matches_the_most_specific_and_respects_method():
    table = _table(_Registry([_meta("/{spa_path:path}", ["GET"]), _meta("/api/uploads", ["POST"])]))
    # POST /api/uploads matches the concrete route, not the catch-all (which is GET-only anyway).
    post = table.matcher_for(_scope("POST", "/api/uploads"))
    assert post is not None
    assert post.payload == "/api/uploads"
    # GET /api/uploads has no matching route (uploads is POST-only), so the catch-all takes it.
    get = table.matcher_for(_scope("GET", "/api/uploads"))
    assert get is not None
    assert get.payload == "/{spa_path:path}"
    # A method no route answers matches nothing.
    assert table.matcher_for(_scope("DELETE", "/api/uploads")) is None


def test_a_route_held_out_of_the_control_plane_covers_no_control_plane_path():
    catch_all = replace(_meta("/{spa_path:path}", ["GET"]), control_plane_excluded=True)
    table = _table(_Registry([catch_all]))
    assert table.matcher_for(_scope("GET", "/api/anything")) is None
    matched = table.matcher_for(_scope("GET", "/a/studio/page"))
    assert matched is not None
    assert matched.payload == "/{spa_path:path}"


def test_a_raw_path_matched_route_is_matched_on_the_raw_target_as_its_router_matches_it():
    record = replace(_meta("/api/records/{key}", ["PUT"]), raw_path_matched=True)
    writes = replace(_meta("/api/records/{key}/writes", ["PUT"]), raw_path_matched=True)
    table = _table(_Registry([record, writes]))
    # The decoded path splits the key; the raw target keeps ``a%2Fwrites`` one segment.
    matched = table.matcher_for(_scope("PUT", "/api/records/a/writes", raw_path="/api/records/a%2Fwrites"))
    assert matched is not None
    assert matched.payload == "/api/records/{key}"
    # A raw target outside ASCII matches no raw-path-matched route.
    assert table.matcher_for({**_scope("PUT", "/api/records/k"), "raw_path": "/api/records/caf\u00e9".encode()}) is None


def test_a_decoded_route_is_matched_on_the_decoded_path_with_the_root_path_stripped():
    table = _table(_Registry([_meta("/api/uploads/{name}", ["POST"])]))
    scope = {**_scope("POST", "/root/api/uploads/a b", raw_path="/root/api/uploads/a%20b"), "root_path": "/root"}
    matched = table.matcher_for(scope)
    assert matched is not None
    assert matched.payload == "/api/uploads/{name}"


def test_a_scope_with_no_method_matches_nothing():
    table = _table(_Registry([_meta("/{spa_path:path}", ["GET"])]))
    assert table.matcher_for({"type": "websocket", "path": "/a", "root_path": ""}) is None
