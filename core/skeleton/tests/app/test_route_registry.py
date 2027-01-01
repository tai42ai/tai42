"""Route-metadata registry tests — the record-time behavior both gates depend on.

Each route DECLARES its behavioral OpenAPI properties (``reload_gated`` /
``reads_body`` / error statuses / success status) through
:class:`DeclaredRouteMetadata`; a route that declares nothing records trivial
defaults. The per-method success content type is the route's own
``success_media_types`` declaration. These tests pin the declared/default handling,
the media-type declaration, and the record-time minimum-bar enforcement.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping

import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton.app.route_registry.metadata import DeclaredRouteMetadata
from tai42_skeleton.app.route_registry.registry import RouteRegistry
from tai42_skeleton.app.route_registry.scan import load_api_routes


async def _plain(request: Request) -> Response:
    """A plain read."""
    return JSONResponse({"data": []})


# -- Declared / default behavioral metadata ----------------------------------


def test_declared_metadata_populates_the_record() -> None:
    registry = RouteRegistry()
    registry.record(
        path="/api/thing",
        methods=["POST"],
        name="submit",
        handler=_plain,
        summary="Thing",
        tags=["t"],
        authed=True,
        action="write",
        request_model=None,
        response_model=None,
        no_body_reason="test fixture: response body not under test",
        declared=DeclaredRouteMetadata(
            reload_gated=True,
            reads_body=True,
            error_statuses=(400, 401, 503),
            success_status=202,
        ),
        door=TEST_ROUTES_DOOR.name,
    )
    (meta,) = registry.routes()
    assert meta.reload_gated is True
    assert meta.reads_body is True
    assert meta.error_statuses == (400, 401, 503)
    assert meta.success_status == 202
    assert meta.name == "submit"


def test_undeclared_route_records_trivial_defaults() -> None:
    # A route that declares nothing (one outside the /api/* spec surface) records
    # trivial defaults — its behavioral metadata is never emitted.
    registry = RouteRegistry()
    registry.record(
        path="/health",
        methods=["GET"],
        name=None,
        handler=_plain,
        summary="Health",
        tags=["t"],
        authed=False,
        request_model=None,
        response_model=None,
        no_body_reason="test fixture: response body not under test",
        door=TEST_ROUTES_DOOR.name,
    )
    (meta,) = registry.routes()
    assert meta.reload_gated is False
    assert meta.reads_body is False
    assert meta.holds_writer_exit is False
    assert meta.answers_leaving is False
    assert meta.error_statuses == ()
    assert meta.success_status == 200


def _record_declaring(registry: RouteRegistry, *, holds_writer_exit: bool, answers_leaving: bool = False) -> None:
    registry.record(
        path="/api/thing",
        methods=["POST"],
        name="change",
        handler=_plain,
        summary="Thing",
        tags=["t"],
        authed=True,
        action="write",
        request_model=None,
        response_model=None,
        no_body_reason="test fixture: response body not under test",
        declared=DeclaredRouteMetadata(
            reload_gated=False,
            reads_body=True,
            holds_writer_exit=holds_writer_exit,
            answers_leaving=answers_leaving,
            error_statuses=(400, 401),
            success_status=200,
        ),
        door=TEST_ROUTES_DOOR.name,
    )


def test_a_route_holding_the_writer_exit_records_that_it_answers_the_leaving_503() -> None:
    # The leaving answer is its own shape, so it is recorded as its own fact, never as a plain
    # ``503`` among the error statuses.
    registry = RouteRegistry()
    _record_declaring(registry, holds_writer_exit=True)
    (meta,) = registry.routes()
    assert meta.holds_writer_exit is True
    assert meta.answers_leaving is True
    assert meta.error_statuses == (400, 401)


def test_a_route_relaying_the_leaving_refusal_records_that_it_answers_it_without_holding_the_exit() -> None:
    registry = RouteRegistry()
    _record_declaring(registry, holds_writer_exit=False, answers_leaving=True)
    (meta,) = registry.routes()
    assert meta.holds_writer_exit is False
    assert meta.answers_leaving is True
    assert meta.error_statuses == (400, 401)


def test_a_route_declaring_no_hold_records_no_leaving_503() -> None:
    registry = RouteRegistry()
    _record_declaring(registry, holds_writer_exit=False)
    (meta,) = registry.routes()
    assert meta.holds_writer_exit is False
    assert meta.answers_leaving is False
    assert meta.error_statuses == (400, 401)


async def _bound_by_name(path_params: Mapping[str, str]) -> int:
    return len(path_params["name"])


def _record_bounded(
    registry: RouteRegistry,
    *,
    max_body_bytes: int | None = None,
    resolve_max_body_bytes: Callable[[Mapping[str, str]], Awaitable[int]] | None = None,
) -> None:
    registry.record(
        path="/api/things/{name}",
        methods=["POST"],
        name="thing",
        handler=_plain,
        summary="Thing",
        tags=["t"],
        authed=True,
        action="write",
        request_model=None,
        response_model=None,
        no_body_reason="test fixture: response body not under test",
        declared=DeclaredRouteMetadata(
            reload_gated=False,
            reads_body=True,
            error_statuses=(),
            success_status=200,
            max_body_bytes=max_body_bytes,
            resolve_max_body_bytes=resolve_max_body_bytes,
        ),
        door=TEST_ROUTES_DOOR.name,
    )


def test_a_body_bound_resolved_per_request_is_recorded() -> None:
    registry = RouteRegistry()
    _record_bounded(registry, resolve_max_body_bytes=_bound_by_name)
    (meta,) = registry.routes()
    assert meta.resolve_max_body_bytes is _bound_by_name
    assert meta.max_body_bytes is None


def test_a_fixed_body_bound_records_no_resolver() -> None:
    registry = RouteRegistry()
    _record_bounded(registry, max_body_bytes=30)
    (meta,) = registry.routes()
    assert meta.max_body_bytes == 30
    assert meta.resolve_max_body_bytes is None


def test_a_body_bound_both_fixed_and_resolved_is_refused() -> None:
    registry = RouteRegistry()
    with pytest.raises(ValueError, match="declares both max_body_bytes and resolve_max_body_bytes"):
        _record_bounded(registry, max_body_bytes=30, resolve_max_body_bytes=_bound_by_name)
    assert list(registry.routes()) == []


def test_docstring_becomes_description() -> None:
    registry = RouteRegistry()
    registry.record(
        path="/api/plain",
        methods=["GET"],
        name=None,
        handler=_plain,
        summary="Plain",
        tags=["t"],
        authed=False,
        request_model=None,
        response_model=None,
        no_body_reason="test fixture: response body not under test",
        door=TEST_ROUTES_DOOR.name,
    )
    (meta,) = registry.routes()
    assert meta.description == "A plain read."


# -- Success media-type declaration ------------------------------------------


def _record_media(
    registry: RouteRegistry,
    methods: list[str],
    media: dict[str, tuple[str, ...]] | None,
    *,
    enveloped: bool = True,
) -> None:
    from pydantic import BaseModel

    class _Body(BaseModel):
        ok: bool

    registry.record(
        path="/api/declared",
        methods=methods,
        name=None,
        handler=_plain,
        summary="Declared",
        tags=["t"],
        authed=False,
        request_model=None,
        response_model=_Body,
        enveloped=enveloped,
        success_media_types=media,
        door=TEST_ROUTES_DOOR.name,
    )


def test_an_undeclared_method_publishes_json() -> None:
    registry = RouteRegistry()
    _record_media(registry, ["GET", "POST"], None)
    (meta,) = registry.routes()
    assert meta.success_media_types == {"GET": ("application/json",), "POST": ("application/json",)}


def test_a_declared_method_publishes_its_types_and_the_rest_json() -> None:
    registry = RouteRegistry()
    _record_media(registry, ["GET", "POST"], {"GET": ("text/csv", "application/octet-stream")})
    (meta,) = registry.routes()
    assert meta.success_media_types == {"GET": ("text/csv", "application/octet-stream"), "POST": ("application/json",)}


def test_a_media_key_outside_the_methods_is_refused() -> None:
    with pytest.raises(ValueError, match="names method 'POST', which the route does not serve"):
        _record_media(RouteRegistry(), ["GET"], {"POST": ("text/plain",)})


def test_an_empty_media_tuple_is_refused() -> None:
    with pytest.raises(ValueError, match="must name at least one media type"):
        _record_media(RouteRegistry(), ["GET"], {"GET": ()})


def test_a_non_json_type_on_a_raw_json_body_is_refused() -> None:
    with pytest.raises(ValueError, match="non-JSON type on an enveloped=False route"):
        _record_media(RouteRegistry(), ["GET"], {"GET": ("text/html",)}, enveloped=False)


def test_a_raw_json_body_may_declare_json() -> None:
    registry = RouteRegistry()
    _record_media(registry, ["GET"], {"GET": ("application/json",)}, enveloped=False)
    (meta,) = registry.routes()
    assert meta.success_media_types == {"GET": ("application/json",)}


# -- Record-time minimum bar --------------------------------------------------


def test_missing_summary_is_rejected_loudly() -> None:
    registry = RouteRegistry()
    with pytest.raises(ValueError, match="summary"):
        registry.record(
            path="/api/x",
            methods=["GET"],
            name=None,
            handler=_plain,
            summary="",
            tags=["t"],
            authed=True,
            request_model=None,
            response_model=None,
            door=TEST_ROUTES_DOOR.name,
        )


def test_missing_tags_is_rejected_loudly() -> None:
    registry = RouteRegistry()
    with pytest.raises(ValueError, match="tag"):
        registry.record(
            path="/api/x",
            methods=["GET"],
            name=None,
            handler=_plain,
            summary="X",
            tags=[],
            authed=True,
            request_model=None,
            response_model=None,
            door=TEST_ROUTES_DOOR.name,
        )


# -- Surface version ----------------------------------------------------------


def test_version_moves_on_every_record() -> None:
    # A consumer that derives a table from the registry (the rate limiter's public-route
    # coverage) memoizes against this number: it must move on EVERY record, including a
    # reload re-recording the same metadata, or that consumer keeps matching requests
    # against the previous deployment's doors.
    registry = RouteRegistry()
    start = registry.version
    for _ in range(2):
        registry.record(
            path="/api/thing",
            methods=["GET"],
            name=None,
            handler=_plain,
            summary="Thing",
            tags=["t"],
            authed=True,
            action="read",
            request_model=None,
            response_model=None,
            no_body_reason="test fixture: response body not under test",
            door=TEST_ROUTES_DOOR.name,
        )
    assert registry.version == start + 2


def test_version_does_not_move_on_a_refused_record() -> None:
    # The bump rides the recorded route, not the attempt: a refused registration leaves
    # the surface unchanged and must not invalidate a consumer's table.
    registry = RouteRegistry()
    start = registry.version
    with pytest.raises(ValueError, match="summary"):
        registry.record(
            path="/api/x",
            methods=["GET"],
            name=None,
            handler=_plain,
            summary="",
            tags=["t"],
            authed=True,
            request_model=None,
            response_model=None,
            door=TEST_ROUTES_DOOR.name,
        )
    assert registry.version == start


def test_load_api_routes_returns_only_api_paths() -> None:
    routes = load_api_routes()
    assert routes
    assert all(meta.path.startswith("/api/") for meta in routes)
    # /health and /ready are registered but are not part of the /api surface.
    assert not any(meta.path in ("/health", "/ready") for meta in routes)
