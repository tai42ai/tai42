"""``HttpSurface.custom_route`` mount resolution: relative-path resolution under a
binding, explicit-authed rejection, undeclared rejection, and off a binding
the core-route passthrough and the refusal of a plugin module's route."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast

import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from tai42_contract.plugins import RouteDecl
from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton.app.http import HttpSurface
from tai42_skeleton.app.mount_map import MountBinding, MountRegistrationError, bind_module
from tai42_skeleton.app.route_registry.metadata import RouteOwner
from tai42_skeleton.app.route_registry.registry import RouteRegistry
from tai42_skeleton.app.server import TaiMCP


async def _handler(request: Request) -> Response:
    """A plain handler."""
    return JSONResponse({"data": {}})


class _FakeFastMCP:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        # Mirror FastMCP's real route table: the surface's in-place edits reach into it.
        self._additional_http_routes: list[Route] = []

    def custom_route(self, path: str, methods: list[str], name: str | None, include_in_schema: bool):
        self.calls.append((path, tuple(methods)))

        def decorator(fn):
            self._additional_http_routes.append(
                Route(path, endpoint=fn, methods=methods, name=name, include_in_schema=include_in_schema)
            )
            return fn

        return decorator


class _FakeApp:
    def __init__(self) -> None:
        self._fast_mcp = _FakeFastMCP()


@pytest.fixture
def surface(monkeypatch: pytest.MonkeyPatch) -> HttpSurface:
    registry = RouteRegistry()
    monkeypatch.setattr("tai42_skeleton.app.http.route_registry", registry)
    app = _FakeApp()
    bound = HttpSurface(app)  # type: ignore[arg-type]
    bound._registry = registry  # type: ignore[attr-defined]  # test-only handle
    return bound


def _register(surface: HttpSurface, path: str, methods: list[str], *, handler=_handler, **extra: object):
    return surface.custom_route(
        path,
        methods,
        summary="s",
        tags=["t"],
        response_model=None,
        no_body_reason="test fixture: response body not under test",
        door=TEST_ROUTES_DOOR.name,
        **extra,  # type: ignore[arg-type]
    )(handler)


def _binding(base: str = "acme/one", *, path: str = "/ping", public: bool = True) -> MountBinding:
    return MountBinding("acme/one", "web", base, (RouteDecl(path=path, methods=["GET"], public=public),))


def test_core_route_off_binding_keeps_absolute_path_and_defaults_authed_true(surface: HttpSurface) -> None:
    _register(surface, "/api/thing", ["POST"], action="write")
    fast_mcp = cast(_FakeFastMCP, surface._app._fast_mcp)  # type: ignore[attr-defined]
    assert fast_mcp.calls[0][0] == "/api/thing"
    meta = surface._registry.match("/api/thing", "POST")  # type: ignore[attr-defined]
    assert meta is not None
    assert meta.authed is True
    assert meta.owner.kind == "core"


def test_declared_public_plugin_route_resolves_to_absolute_public(surface: HttpSurface) -> None:
    with bind_module(_binding()):
        _register(surface, "/ping", ["GET"])
    fast_mcp = cast(_FakeFastMCP, surface._app._fast_mcp)  # type: ignore[attr-defined]
    assert fast_mcp.calls[0][0] == "/api/acme/one/ping"
    meta = surface._registry.match("/api/acme/one/ping", "GET")  # type: ignore[attr-defined]
    assert meta is not None
    assert meta.public is True
    assert meta.authed is False
    assert meta.owner == RouteOwner(kind="plugin", owner_ref="acme/one", item_name="web")


def test_declared_authed_plugin_route_resolves_to_absolute_authed(surface: HttpSurface) -> None:
    with bind_module(_binding(path="/gate", public=False)):
        _register(surface, "/gate", ["GET"], action="read")
    meta = surface._registry.match("/api/acme/one/gate", "GET")  # type: ignore[attr-defined]
    assert meta is not None
    assert meta.public is False
    assert meta.authed is True


def test_explicit_authed_on_declared_route_is_rejected(surface: HttpSurface) -> None:
    with pytest.raises(MountRegistrationError, match="explicit authed"), bind_module(_binding()):
        _register(surface, "/ping", ["GET"], authed=True)


def test_undeclared_route_under_binding_is_rejected(surface: HttpSurface) -> None:
    with pytest.raises(MountRegistrationError, match="not declared"), bind_module(_binding()):
        _register(surface, "/nope", ["GET"])


def test_a_plugin_modules_route_off_a_binding_is_rejected(
    surface: HttpSurface, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def opened(request: Request) -> Response:
        return JSONResponse({})

    opened.__module__ = "acme_one.tools"
    spec = SimpleNamespace(ref="acme/one")
    monkeypatch.setattr(
        "tai42_skeleton.app.mount_map.packaged_spec_for_module",
        lambda module: spec if module == "acme_one.tools" else None,
    )

    with pytest.raises(MountRegistrationError, match="outside the import"):
        _register(surface, "/whatever", ["GET"], handler=opened, action="read")

    fast_mcp = cast(_FakeFastMCP, surface._app._fast_mcp)  # type: ignore[attr-defined]
    assert fast_mcp._additional_http_routes == []
    assert surface._registry.match("/whatever", "GET") is None  # type: ignore[attr-defined]


def test_mount_base_returns_resolved_base_under_binding(surface: HttpSurface) -> None:
    with bind_module(_binding()):
        assert surface.mount_base() == "/api/acme/one"
        _register(surface, "/ping", ["GET"])


def test_mount_base_follows_the_override_base(surface: HttpSurface) -> None:
    with bind_module(_binding(base="acme/remapped")):
        assert surface.mount_base() == "/api/acme/remapped"
        _register(surface, "/ping", ["GET"])


def test_mount_base_raises_off_binding(surface: HttpSurface) -> None:
    with pytest.raises(MountRegistrationError, match="no mount binding present"):
        surface.mount_base()


def test_declared_route_resolves_through_the_full_facade(monkeypatch: pytest.MonkeyPatch) -> None:
    # The production door: tai42_app.http / TaiMCP.http -> HttpFacet -> HttpSurface.
    # A declared plugin route registers cleanly with NO explicit authed, resolving to
    # the mounted absolute path and public (authed False) from its declaration.
    registry = RouteRegistry()
    monkeypatch.setattr("tai42_skeleton.app.http.route_registry", registry)
    app = TaiMCP(name="mount-facade")

    with bind_module(_binding()):
        app.http.custom_route(
            "/ping",
            ["GET"],
            summary="s",
            tags=["t"],
            response_model=None,
            no_body_reason="test fixture",
            door=TEST_ROUTES_DOOR.name,
        )(_handler)

    meta = registry.match("/api/acme/one/ping", "GET")
    assert meta is not None
    assert meta.public is True
    assert meta.authed is False
    assert meta.owner == RouteOwner(kind="plugin", owner_ref="acme/one", item_name="web")


def _fastmcp_paths(surface: HttpSurface) -> list[str]:
    fast_mcp = cast(_FakeFastMCP, surface._app._fast_mcp)  # type: ignore[attr-defined]
    return [route.path for route in fast_mcp._additional_http_routes]


def test_core_route_through_the_facade_defaults_authed_true(monkeypatch: pytest.MonkeyPatch) -> None:
    # Off a binding, the facade's authed default (None) resolves to True at the
    # surface, so a core caller stays authenticated by default.
    registry = RouteRegistry()
    monkeypatch.setattr("tai42_skeleton.app.http.route_registry", registry)
    app = TaiMCP(name="mount-facade-core")

    app.http.custom_route(
        "/api/thing",
        ["POST"],
        summary="s",
        tags=["t"],
        response_model=None,
        no_body_reason="test fixture",
        action="write",
        door=TEST_ROUTES_DOOR.name,
    )(_handler)

    meta = registry.match("/api/thing", "POST")
    assert meta is not None
    assert meta.authed is True
    assert meta.owner.kind == "core"


def test_self_service_flag_threads_through_the_facade(monkeypatch: pytest.MonkeyPatch) -> None:
    # The production door a plugin calls: tai42_app.http / TaiMCP.http -> HttpFacet ->
    # HttpSurface -> route_registry. A route registering self_service=True records a
    # RouteMetadata whose self_service is True, so the access-control gate reads
    # the declaration off it; the flag must ride every forwarder on that path.
    registry = RouteRegistry()
    monkeypatch.setattr("tai42_skeleton.app.http.route_registry", registry)
    app = TaiMCP(name="self-service-facade")

    app.http.custom_route(
        "/api/thing",
        ["POST"],
        summary="s",
        tags=["t"],
        response_model=None,
        no_body_reason="test fixture",
        action="write",
        self_service=True,
        door=TEST_ROUTES_DOOR.name,
    )(_handler)

    meta = registry.match("/api/thing", "POST")
    assert meta is not None
    assert meta.self_service is True


def test_self_service_defaults_false_through_the_facade(monkeypatch: pytest.MonkeyPatch) -> None:
    # Omitting self_service at the facade records the default False, so a route is
    # self-service only when it declares it.
    registry = RouteRegistry()
    monkeypatch.setattr("tai42_skeleton.app.http.route_registry", registry)
    app = TaiMCP(name="self-service-default-facade")

    app.http.custom_route(
        "/api/thing",
        ["POST"],
        summary="s",
        tags=["t"],
        response_model=None,
        no_body_reason="test fixture",
        action="write",
        door=TEST_ROUTES_DOOR.name,
    )(_handler)

    meta = registry.match("/api/thing", "POST")
    assert meta is not None
    assert meta.self_service is False


# -- route reach declarations: pre_auth / any_authenticated against publicness ---------


def test_core_route_records_its_declared_reach(surface: HttpSurface) -> None:
    _register(surface, "/api/entry/exchange", ["POST"], authed=False, pre_auth=True)
    _register(surface, "/api/whoami", ["GET"], action="read", any_authenticated=True)
    registry = cast(RouteRegistry, surface._registry)  # type: ignore[attr-defined]
    entry = registry.match("/api/entry/exchange", "POST")
    whoami = registry.match("/api/whoami", "GET")
    assert entry is not None
    assert (entry.pre_auth, entry.any_authenticated, entry.public) == (True, False, True)
    assert whoami is not None
    assert (whoami.pre_auth, whoami.any_authenticated, whoami.public) == (False, True, False)


def test_pre_auth_on_an_authenticated_core_route_is_a_registration_error(surface: HttpSurface) -> None:
    with pytest.raises(ValueError, match=r"^route '/api/entry/exchange' declares pre_auth=True but is authenticated$"):
        _register(surface, "/api/entry/exchange", ["POST"], action="write", pre_auth=True)
    registry = cast(RouteRegistry, surface._registry)  # type: ignore[attr-defined]
    assert registry.routes() == []
    assert _fastmcp_paths(surface) == []


def test_any_authenticated_on_a_public_core_route_is_a_registration_error(surface: HttpSurface) -> None:
    with pytest.raises(ValueError, match=r"^route '/api/whoami' declares any_authenticated=True but is public$"):
        _register(surface, "/api/whoami", ["GET"], authed=False, any_authenticated=True)
    assert _fastmcp_paths(surface) == []


def test_declared_public_plugin_route_may_declare_pre_auth(surface: HttpSurface) -> None:
    with bind_module(_binding()):
        _register(surface, "/ping", ["GET"], pre_auth=True)
    meta = surface._registry.match("/api/acme/one/ping", "GET")  # type: ignore[attr-defined]
    assert meta is not None
    assert meta.pre_auth is True
    assert meta.public is True


def test_pre_auth_on_a_declared_authenticated_plugin_route_is_a_registration_error(surface: HttpSurface) -> None:
    with (
        pytest.raises(ValueError, match=r"^route '/api/acme/one/gate' declares pre_auth=True but is authenticated$"),
        bind_module(_binding(path="/gate", public=False)),
    ):
        _register(surface, "/gate", ["GET"], action="read", pre_auth=True)


def test_any_authenticated_on_a_declared_public_plugin_route_is_a_registration_error(surface: HttpSurface) -> None:
    with (
        pytest.raises(ValueError, match=r"^route '/api/acme/one/ping' declares any_authenticated=True but is public$"),
        bind_module(_binding()),
    ):
        _register(surface, "/ping", ["GET"], any_authenticated=True)


def test_operation_route_passes_its_declared_reach_through(surface: HttpSurface) -> None:
    from tai42_skeleton.operations import register_operation_route
    from tai42_skeleton.operations.decorator import operation, operation_metadata_of
    from tai42_skeleton.operations.registry import OperationRegistry

    ops = OperationRegistry()

    @operation(summary="Exchange an entry code", tags=["t"], no_body_reason="test fixture", registry=ops)
    async def exchange_entry() -> None:
        """Exchange."""

    @operation(summary="Describe the caller", tags=["t"], no_body_reason="test fixture", registry=ops)
    async def describe_caller() -> None:
        """Describe."""

    @operation(summary="Rotate an own item", tags=["t"], no_body_reason="test fixture", registry=ops)
    async def rotate_own() -> None:
        """Rotate."""

    holder = type("_App", (), {"_http_surface": surface})()
    register_operation_route(
        holder,
        operation_metadata_of(exchange_entry),
        path="/api/entry/exchange",
        method="POST",
        authed=False,
        pre_auth=True,
        door=TEST_ROUTES_DOOR.name,
    )
    register_operation_route(
        holder,
        operation_metadata_of(describe_caller),
        path="/api/whoami",
        method="GET",
        action="read",
        any_authenticated=True,
        door=TEST_ROUTES_DOOR.name,
    )
    register_operation_route(
        holder,
        operation_metadata_of(rotate_own),
        path="/api/auth/own/rotate",
        method="POST",
        action="write",
        self_service=True,
        door=TEST_ROUTES_DOOR.name,
    )
    registry = cast(RouteRegistry, surface._registry)  # type: ignore[attr-defined]
    entry = registry.match("/api/entry/exchange", "POST")
    whoami = registry.match("/api/whoami", "GET")
    rotate = registry.match("/api/auth/own/rotate", "POST")
    assert entry is not None
    assert entry.pre_auth is True
    assert whoami is not None
    assert whoami.any_authenticated is True
    assert rotate is not None
    assert rotate.self_service is True


def test_operation_route_refuses_pre_auth_while_authenticated(surface: HttpSurface) -> None:
    from tai42_skeleton.operations import register_operation_route
    from tai42_skeleton.operations.decorator import operation, operation_metadata_of
    from tai42_skeleton.operations.registry import OperationRegistry

    ops = OperationRegistry()

    @operation(summary="Exchange an entry code", tags=["t"], no_body_reason="test fixture", registry=ops)
    async def exchange_entry() -> None:
        """Exchange."""

    holder = type("_App", (), {"_http_surface": surface})()
    with pytest.raises(ValueError, match=r"^route '/api/entry/exchange' declares pre_auth=True but is authenticated$"):
        register_operation_route(
            holder,
            operation_metadata_of(exchange_entry),
            path="/api/entry/exchange",
            method="POST",
            pre_auth=True,
            door=TEST_ROUTES_DOOR.name,
        )
