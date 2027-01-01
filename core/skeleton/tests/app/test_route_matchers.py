"""The shared route matcher table the app-level middlewares build on: the projection-driven
compile in serving order (:func:`build_route_matchers`), the per-request lookup
(:class:`RouteMatcherTable`) over the committed generation, and its control-plane exclusion."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, cast
from urllib.parse import unquote

import pytest
from starlette.routing import Match
from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton.app.raw_path_route import RawPathRoute
from tai42_skeleton.app.route_registry.metadata import RouteMetadata
from tai42_skeleton.app.route_registry.route_matchers import RouteMatcherTable, build_route_matchers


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


def test_build_keeps_every_route_in_its_place():
    routes = [
        _meta("/a", ["POST"], max_body_bytes=10),
        _meta("/b", ["POST"]),
        _meta("/c", ["POST"], max_body_bytes=20),
    ]
    table = build_route_matchers(routes, lambda meta: meta.max_body_bytes)
    assert [(matcher.template, matcher.payload) for matcher in table] == [("/a", 10), ("/b", None), ("/c", 20)]


def _capped(*routes: RouteMetadata) -> RouteMatcherTable[int]:
    """The table of the routes declaring a bound, as the body cap builds it."""
    return RouteMatcherTable(lambda meta: meta.max_body_bytes, cast(Any, _Registry(list(routes))))


def _bound_on(table: RouteMatcherTable[int], path: str, method: str = "POST") -> int | None:
    matched = table.matcher_for(_scope(method, path))
    return None if matched is None else matched.payload


@pytest.mark.parametrize("name", ["att", "attachment"])
def test_the_first_of_two_routes_that_match_answers_whatever_a_parameter_is_called(name: str):
    import_route = _meta("/items/{id}/import", ["POST"], max_body_bytes=100)
    wide = _meta(f"/items/{{id}}/{{{name}}}", ["POST"], max_body_bytes=10)
    assert _bound_on(_capped(import_route, wide), "/items/7/import") == 100
    assert _bound_on(_capped(import_route, wide), "/items/7/photo") == 10
    assert _bound_on(_capped(wide, import_route), "/items/7/import") == 10


def test_a_route_the_projection_says_nothing_of_keeps_its_requests_from_a_later_one():
    unbounded = _meta("/items/{id}/import", ["POST"])
    wide = _meta("/items/{id}/{attachment}", ["POST"], max_body_bytes=10)
    assert _bound_on(_capped(unbounded, wide), "/items/7/import") is None
    assert _bound_on(_capped(unbounded, wide), "/items/7/photo") == 10
    assert _bound_on(_capped(wide, unbounded), "/items/7/import") == 10


def test_a_route_of_another_method_takes_nothing_from_a_later_one():
    table = _capped(
        _meta("/items/{id}/import", ["GET"]),
        _meta("/items/{id}/{attachment}", ["POST"], max_body_bytes=10),
    )
    assert _bound_on(table, "/items/7/import") == 10


def test_a_typed_parameter_covers_its_own_values_alone():
    table = _capped(_meta("/items/{id:int}", ["POST"]), _meta("/items/{rest:path}", ["POST"], max_body_bytes=10))
    assert _bound_on(table, "/items/7") is None
    assert _bound_on(table, "/items/a/b") == 10


def test_a_get_route_answers_head_too():
    (matcher,) = build_route_matchers([_meta("/api/uploads", ["GET"])], lambda meta: meta.path)
    assert matcher.methods == {"GET", "HEAD"}


class _Registry:
    """A stand-in registry: its served routes, its version, and the control plane its router holds."""

    def __init__(self, routes: list[RouteMetadata]) -> None:
        self.routes = routes
        self.version = 1

    def serving_routes(self) -> list[RouteMetadata]:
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


def test_matcher_for_respects_the_method():
    table = _table(_Registry([_meta("/api/uploads", ["POST"]), _meta("/{spa_path:path}", ["GET"])]))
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


async def _endpoint(request: Any) -> Any:  # pragma: no cover - never invoked; only matched
    raise AssertionError("the endpoint is only matched")


def _params_of(meta: RouteMetadata, scope: dict[str, Any]) -> dict[str, str]:
    found = _table(_Registry([meta])).match_for(scope)
    assert found is not None
    matcher, matched = found
    return matcher.path_params(scope, matched)


@pytest.mark.parametrize("sent", ["plain", "a%20b", "a%2Fb", "a%252Fb", "caf%C3%A9"])
def test_a_raw_path_matched_route_gives_the_parameters_its_router_gives(sent: str):
    template = "/api/records/{key}/writes"
    scope = _scope("PUT", f"/root/api/records/{unquote(sent)}/writes", raw_path=f"/root/api/records/{sent}/writes")
    scope["root_path"] = "/root"
    match, child_scope = RawPathRoute(template, _endpoint, methods=["PUT"]).matches(scope)
    assert match is Match.FULL
    params = _params_of(replace(_meta(template, ["PUT"]), raw_path_matched=True), scope)
    assert params == child_scope["path_params"] == {"key": unquote(sent)}


@pytest.mark.parametrize("raw_path_matched", [True, False])
def test_parameters_matched_on_the_decoded_path_are_not_decoded_again(raw_path_matched: bool):
    # No raw target in the scope: the path is decoded already, so an escape left in it is the value's own.
    record = replace(_meta("/api/records/{key}", ["PUT"]), raw_path_matched=raw_path_matched)
    assert _params_of(record, _scope("PUT", "/api/records/a%20b")) == {"key": "a%20b"}


def test_a_route_of_no_parameters_gives_none():
    assert _params_of(_meta("/api/uploads", ["POST"]), _scope("POST", "/api/uploads")) == {}
