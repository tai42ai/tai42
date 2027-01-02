"""``TaiMCP`` server-surface coverage.

Split between:
* a throwaway (unstarted) ``TaiMCP`` for the thin FastMCP forwarders, the
  registration decorators, the property accessors, and the "not started" guards
  (constructing one does NOT bind the global ``tai42_app``); and
* the process ``app`` driven through ``app_context`` with fixture manifests for
  the tool/extension/toolkit registration paths, ``run_tool``,
  ``get_client_tools``, and the MCP-tool binding.

The app's public surface is the 13 facet namespaces (``app.tools``,
``app.backends``, ...); the per-feature impl members are private. Tests drive the
app through the facets and patch the private impl members directly.
"""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, cast, override
from unittest.mock import AsyncMock, MagicMock, patch, sentinel

import fastmcp
import pytest
from fastmcp.server.auth import StaticTokenVerifier
from fastmcp.tools.function_tool import FunctionTool
from starlette.routing import Mount
from starlette.testclient import TestClient
from starlette.types import ASGIApp
from tai42_contract.app import tai42_app
from tai42_contract.backend import Backend
from tai42_contract.errors import OperationError
from tai42_contract.extensions import ExtensionKind
from tai42_contract.manifest import MCPConfig, TaiMCPConfig
from tai42_contract.storage import ObjectStat, Storage
from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton.app import error_envelope
from tai42_skeleton.app import server as server_module
from tai42_skeleton.app.instance import app
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.app.transport_stream import TransportStreamDrainExemptMiddleware
from tai42_skeleton.interactions.served_media import load_served_media
from tai42_skeleton.interactions.served_reference import deployment_media_id
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace.compat import CorePluginBootError
from tai42_skeleton.middleware.audit_log import AuditLogMiddleware
from tai42_skeleton.middleware.body_limit import BodyLimitMiddleware
from tai42_skeleton.middleware.door_deposit import DoorDepositMiddleware
from tai42_skeleton.middleware.rate_limit import RateLimitMiddleware
from tai42_skeleton.middleware.writer_exit import WriterExitMiddleware
from tai42_skeleton.monitoring import registry as monitoring_registry
from tai42_skeleton.storage.ownership import stored_ids_starting_with
from tai42_skeleton.storage.stored_files import StoredFileUses
from tai42_skeleton.tools.binding.errors import UnknownToolError

from .._fakes.access_control_gate import set_access_control
from .._fakes.mcp_surface import clean_server
from .._http_requests import http_request
from .._http_responses import response_json

pytestmark = [pytest.mark.usefixtures("door_context"), pytest.mark.usefixtures(clean_server.__name__)]

if TYPE_CHECKING:
    from tai42_skeleton.template import ResourceManager


class _Storage(Storage):
    """Minimal concrete ``Storage`` used as a real ``type[Storage]`` sentinel."""

    async def load(self, path: str) -> str: ...
    async def list(self, directory: str | None = None) -> list[str]: ...
    async def upload(self, path: str, content: str) -> None: ...
    async def delete(self, path: str) -> None: ...
    async def stat(self, path: str) -> ObjectStat: ...
    async def load_range(self, path: str, start: int, length: int) -> bytes: ...


def _fresh() -> TaiMCP:
    # Constructing a TaiMCP does not bind the global handle, so it is a safe
    # throwaway for surface tests that don't need a started app.
    return TaiMCP(name="srv-under-test", version="9.9")


# -- properties / not-started guards ------------------------------------------


def test_basic_properties():
    a = _fresh()
    # Server metadata is read through the raw FastMCP escape hatch, not a
    # per-method delegate on the app class.
    assert a.fastmcp is a._fast_mcp
    assert a.fastmcp.name == "srv-under-test"
    assert a.fastmcp.version == "9.9"
    assert a.fastmcp.instructions is None
    # Auth is read FRESH from access-control settings per epoch: an app carries an
    # adapter exactly when access control is enabled, not a passed-in default.
    from tai42_skeleton.access_control.settings import access_control_settings

    assert (a.fastmcp.auth is not None) == access_control_settings().enable
    assert a.config.config_manager is a._config_manager
    assert a.sub_app.mcp_sub_app_router is a._mcp_sub_app_router
    assert a.backends.backend is None


def test_fastmcp_accessor_returns_live_server_and_registers():
    """The ``fastmcp`` accessor is the live server, and registrations made
    THROUGH it (prompt, middleware) are live on that same server — the
    ungoverned escape hatch the facets don't wrap."""
    a = _fresh()
    assert a.fastmcp is a._fast_mcp

    @a.fastmcp.prompt
    def greet() -> str:
        """A prompt."""
        return "hi"

    prompts = asyncio.run(a.fastmcp.list_prompts())
    assert "greet" in {p.name for p in prompts}

    from fastmcp.server.middleware import Middleware

    class _Mw(Middleware):
        pass

    mw = _Mw()
    a.fastmcp.add_middleware(mw)
    assert mw in a.fastmcp.middleware


def test_live_manifest_and_tool_title_require_start():
    a = _fresh()
    with pytest.raises(RuntimeError, match="not started"):
        _ = a.admin.live_manifest
    with pytest.raises(RuntimeError, match="not started"):
        a.tools.tool_title(lambda: None)
    with pytest.raises(RuntimeError, match="not started"):
        a._mcp_tools(TaiMCPConfig(title="x", config=MCPConfig(type="http", url="http://x")), [])


# -- FastMCP forwarders -------------------------------------------------------


def test_run_and_run_async_and_custom_route_forward():
    a = _fresh()
    mcp = a._serving_core._fast_mcp = MagicMock()
    mcp.run_async = AsyncMock()

    a.run("stdio", show_banner=False, x=1)
    mcp.run.assert_called_once_with("stdio", False, x=1)

    asyncio.run(a.run_async("http", show_banner=True, y=2))
    mcp.run_async.assert_awaited_once_with("http", True, y=2)

    a.http.custom_route(
        "/p",
        ["GET"],
        name="n",
        include_in_schema=False,
        summary="P",
        tags=["t"],
        response_model=None,
        door=TEST_ROUTES_DOOR.name,
    )
    mcp.custom_route.assert_called_once_with("/p", ["GET"], "n", False)


@pytest.mark.parametrize("shown", [True, False])
@pytest.mark.parametrize("entry", ["run", "run_async"])
def test_the_banner_setting_decides_where_the_call_says_nothing(
    monkeypatch: pytest.MonkeyPatch, entry: str, shown: bool
) -> None:
    monkeypatch.setattr(fastmcp.settings, "show_server_banner", shown)
    a = _fresh()
    serve = AsyncMock()
    monkeypatch.setattr(a._fast_mcp, "run_stdio_async", serve)

    if entry == "run":
        a.run("stdio")
    else:
        asyncio.run(a.run_async("stdio"))

    serve.assert_awaited_once_with(show_banner=shown)


def test_run_backend_requires_configured_backend():
    a = _fresh()
    with pytest.raises(RuntimeError, match="not configured"):
        asyncio.run(a.run_backend(["arg"]))

    launched: list = []

    class _Backend(Backend):
        @property
        def drain_timeout(self) -> float:
            return 30.0

        async def launch(self, args: Sequence[str]) -> None:
            launched.append(args)

    a._backend_holder._backend = _Backend()
    asyncio.run(a.run_backend(["arg"]))
    assert launched == [["arg"]]


class _SizedDrainBackend(Backend):
    """A backend whose drain bound is ``seconds``, as its live settings size it."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds

    @property
    def drain_timeout(self) -> float:
        return self.seconds


def test_run_backend_declares_its_backends_drain_as_the_exit_drain():
    a = _fresh()

    class _Backend(_SizedDrainBackend):
        @override
        async def launch(self, args: Sequence[str]) -> None:
            # The drain is declared before the backend runs: a stop may come at any time.
            assert a.exit_drain.seconds() == 630.0

    backend = _Backend(630.0)
    a._backend_holder._backend = backend
    asyncio.run(a.run_backend(["arg"]))

    # Read at call time: the drain the backend's live settings size.
    backend.seconds = 930.0
    assert a.exit_drain.seconds() == 930.0


def test_run_backend_announces_its_backends_drain_plus_the_apps_shutdown_bounds():
    a = _fresh()
    a.exit_drain.declare_shutdown("module", lambda: 70.0)

    class _Backend(_SizedDrainBackend):
        @override
        async def launch(self, args: Sequence[str]) -> None:
            # The lifespan shutdown runs after the backend's drain, within its declared bounds.
            assert a.exit_drain.seconds() == 700.0

    backend = _Backend(630.0)
    a._backend_holder._backend = backend
    asyncio.run(a.run_backend(["arg"]))

    backend.seconds = 930.0
    assert a.exit_drain.seconds() == 1000.0


def _assert_sub_mcp_mounted(base: MagicMock, a: TaiMCP) -> None:
    """The sub-MCP router is the one ``Mount`` in the base app's route list, at its root prefix."""
    router = a.sub_app.mcp_sub_app_router
    mounts = [route for route in base.router.routes if isinstance(route, Mount)]
    assert [(mount.path, mount.app) for mount in mounts] == [(router.root_prefix, router)]


def test_finalize_app_setup_mounts_router_and_applies_middleware():
    a = _fresh()

    class _PassThrough:
        def __init__(self, app: ASGIApp) -> None:
            self.inner = app

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            await self.inner(scope, receive, send)

    a.http.middleware(_PassThrough)
    base = MagicMock()
    base.router.routes = []
    out = a._http_surface.finalize(base, a._mcp_sub_app_router)
    # The sub-app router is mounted, then the finalize middleware stack wraps the
    # app. finalize applies only the always-on outer RateLimitMiddleware (which
    # rejects before the app is entered); the body-size cap is NOT a finalize
    # wrapper — it is injected into the base app's own Starlette stack (inside that
    # app's ServerErrorMiddleware; see TaiMCP._base_middleware). So this test's
    # _PassThrough wraps RateLimit, which wraps the mounted base.
    _assert_sub_mcp_mounted(base, a)
    assert isinstance(out, _PassThrough)
    assert isinstance(out.inner, RateLimitMiddleware)
    assert out.inner.app is base
    # The lifespan-bearing base app is recorded on the outermost wrapper so the
    # worker can enter its FastMCP lifespan even though a middleware wrapper
    # exposes none.
    assert cast(Any, out).mcp_lifespan_app is base


def test_sse_app_builds_and_finalizes(monkeypatch: pytest.MonkeyPatch):
    # The middleware list asserted is the one access control on builds.
    set_access_control(monkeypatch, enable=True)
    a = _fresh()
    sentinel = MagicMock()
    sentinel.router.routes = []
    with (
        patch.object(server_module, "create_sse_app", return_value=sentinel) as mk,
        patch.object(server_module, "bind_sse_session_ender") as bind,
        patch.object(server_module, "lift_sse_body_cap"),
    ):
        result = a.sse_app()
    mk.assert_called_once()
    # The built app's sessions are ended through its message endpoint when its lifespan closes.
    bind.assert_called_once_with(sentinel, "/messages/")
    # The SSE app must carry the server's auth so /sse + /messages are gated when
    # access control is on (mirrors http_app); an unauthenticated SSE surface
    # would bypass it.
    assert mk.call_args.kwargs["auth"] is a._fast_mcp.auth
    # The base app's OWN middleware list (inside its ServerErrorMiddleware) carries the
    # writer's exit first, so every reply the stack sends passes through it, then the audit
    # trail then the body-size cap: the cap must be in that list so an over-cap escape
    # becomes a 413 before any error handler can commit a 500, and the audit line wraps it
    # so an over-cap 413 is audited like any other outcome; the route's door deposit is innermost.
    assert [m.cls for m in mk.call_args.kwargs["middleware"]] == [
        WriterExitMiddleware,
        AuditLogMiddleware,
        BodyLimitMiddleware,
        TransportStreamDrainExemptMiddleware,
        DoorDepositMiddleware,
    ]
    # The transport's stream (``GET /sse``) is the one exempted from the retire drain.
    assert mk.call_args.kwargs["middleware"][3].kwargs == {"stream_path": "/sse", "carries_replies": True}
    # finalize mounts the sub-app router on the base, then wraps only the always-on
    # outer RateLimitMiddleware around it.
    _assert_sub_mcp_mounted(sentinel, a)
    assert isinstance(result, RateLimitMiddleware)
    assert result.app is sentinel


@pytest.mark.parametrize("transport", ["http", "sse"])
def test_a_pinned_verifier_keeps_the_library_gate_as_the_apps_only_one(transport: str) -> None:
    a = TaiMCP(name="srv-under-test", auth=StaticTokenVerifier(tokens={"t": {"client_id": "c", "scopes": []}}))
    path = "/messages/" if transport == "sse" else "/mcp"
    with TestClient(_built_app(a, transport)) as client:
        assert client.post(path, json={}).status_code == 401
        assert client.post(path, json={}, headers={"Authorization": "Bearer t"}).status_code != 401


def _built_app(a: TaiMCP, transport: str) -> Any:
    return a.sse_app() if transport == "sse" else a.http_app()


@pytest.mark.parametrize("transport", ["http", "sse"])
def test_the_host_and_origin_check_holds_on_every_transport(monkeypatch: pytest.MonkeyPatch, transport: str) -> None:
    set_access_control(monkeypatch, enable=False)
    monkeypatch.setattr(fastmcp.settings, "http_host_origin_protection", True)
    monkeypatch.setattr(fastmcp.settings, "http_allowed_hosts", ["served.example"])
    monkeypatch.setattr(fastmcp.settings, "http_allowed_origins", ["https://trusted.example"])
    path = "/messages/" if transport == "sse" else "/mcp"

    def status(client: TestClient, **headers: str) -> int:
        return client.post(path, json={}, headers=headers).status_code

    with TestClient(_built_app(_fresh(), transport)) as client:
        assert status(client, host="other.example") == 421
        assert status(client, host="served.example", origin="https://other.example") == 403
        assert status(client, host="served.example", origin="https://trusted.example") not in (403, 421)


@pytest.mark.parametrize("debug", [True, False])
@pytest.mark.parametrize("transport", ["http", "sse"])
def test_the_debug_setting_holds_on_every_transport(
    monkeypatch: pytest.MonkeyPatch, transport: str, debug: bool
) -> None:
    monkeypatch.setattr(fastmcp.settings, "debug", debug)
    assert _built_app(_fresh(), transport).mcp_lifespan_app.debug is debug


def test_http_app_builds_and_finalizes(monkeypatch: pytest.MonkeyPatch):
    # The middleware list asserted is the one access control on builds.
    set_access_control(monkeypatch, enable=True)
    a = _fresh()
    sentinel = MagicMock()
    sentinel.router.routes = []
    mcp = a._serving_core._fast_mcp = MagicMock()
    mcp.http_app.return_value = sentinel
    with patch.object(server_module, "lift_streamable_http_body_cap"):
        result = a.http_app(path="/mcp", transport="http")
    mcp.http_app.assert_called_once()
    # The writer's exit, the audit trail and the body-size cap are injected into the base
    # app's own middleware list (inside ServerErrorMiddleware), the writer's exit outermost and the
    # route's door deposit innermost.
    assert [m.cls for m in mcp.http_app.call_args.kwargs["middleware"]] == [
        WriterExitMiddleware,
        AuditLogMiddleware,
        BodyLimitMiddleware,
        TransportStreamDrainExemptMiddleware,
        DoorDepositMiddleware,
    ]
    assert mcp.http_app.call_args.kwargs["middleware"][3].kwargs == {"stream_path": "/mcp", "carries_replies": False}
    _assert_sub_mcp_mounted(sentinel, a)
    # finalize wraps only the always-on outer RateLimitMiddleware around the base.
    assert isinstance(result, RateLimitMiddleware)
    assert result.app is sentinel


def _assert_error_handlers_installed(sentinel: MagicMock) -> None:
    from tai42_kit.db import MigrationDiscoveryError, SchemaOutOfDateError

    from tai42_skeleton.marketplace.compat import CorePluginBootError
    from tai42_skeleton.operations._broadcast import FleetBroadcastError

    sentinel.add_exception_handler.assert_any_call(Exception, error_envelope.internal_error_handler)
    sentinel.add_exception_handler.assert_any_call(FleetBroadcastError, error_envelope.fleet_broadcast_error_handler)
    sentinel.add_exception_handler.assert_any_call(CorePluginBootError, error_envelope.core_plugin_boot_error_handler)
    sentinel.add_exception_handler.assert_any_call(SchemaOutOfDateError, error_envelope.schema_gate_error_handler)
    sentinel.add_exception_handler.assert_any_call(MigrationDiscoveryError, error_envelope.schema_gate_error_handler)
    sentinel.add_exception_handler.assert_any_call(404, error_envelope.not_found_handler)


def test_sse_app_registers_error_handlers():
    # The shared error-envelope handlers are installed on the base app's own exception table,
    # so every adapter route on the SSE serving path answers the generic {"error", "error_id"}
    # 500, the {"error": "not found"} 404, and a reload plugin boot-abort reaches the caller.
    a = _fresh()
    sentinel = MagicMock()
    with (
        patch.object(server_module, "create_sse_app", return_value=sentinel),
        patch.object(server_module, "bind_sse_session_ender"),
        patch.object(server_module, "lift_sse_body_cap"),
    ):
        a.sse_app()
    _assert_error_handlers_installed(sentinel)


def test_http_app_registers_error_handlers():
    # The same handlers are installed on the http serving path's base app.
    a = _fresh()
    sentinel = MagicMock()
    mcp = a._serving_core._fast_mcp = MagicMock()
    mcp.http_app.return_value = sentinel
    with patch.object(server_module, "lift_streamable_http_body_cap"):
        a.http_app(path="/mcp", transport="http")
    _assert_error_handlers_installed(sentinel)


def test_internal_error_handler_mints_id_and_hides_detail():
    # S1: the handler mints a correlation id, hides internal exception text, and
    # stamps the id on the exception for the embedding factory's dispatch net.
    exc = RuntimeError("host db://user:pw@internal boom")
    resp = asyncio.run(error_envelope.internal_error_handler(http_request("GET", "/api/secret-path"), exc))
    assert resp.status_code == 500
    body = response_json(resp)
    assert body["error"] == "Internal Server Error"
    assert body["error_id"]  # a non-empty correlation id
    assert "boom" not in bytes(resp.body).decode()  # internal text never reaches the client
    assert getattr(exc, "error_id", None) == body["error_id"]  # stamped for the dispatch net to correlate


def test_core_plugin_boot_error_handler_surfaces_the_reason():
    # A reload door drives an epoch rebuild; a manifest plugin that cannot load aborts THAT
    # rebuild, and the operator-facing message (module, kind, reason) reaches the caller as a
    # non-2xx envelope — never the generic masked 500 — so the CLI prints it and exits non-zero.
    exc = CorePluginBootError("tools plugin 'acme_tools' failed to import: No module named 'acme_tools'")
    resp = asyncio.run(error_envelope.core_plugin_boot_error_handler(http_request("POST", "/api/config/reload"), exc))
    assert resp.status_code == 500
    body = response_json(resp)
    assert body["error"] == "tools plugin 'acme_tools' failed to import: No module named 'acme_tools'"


def test_fleet_broadcast_error_surfaces_a_plugin_boot_cause():
    # A reload that broadcasts to the fleet wraps a failed local rebuild as FleetBroadcastError;
    # when the cause is a plugin boot-abort, the reason plus the fleet report reach the caller.
    from tai42_skeleton.app.bus.models import FleetResult
    from tai42_skeleton.operations._broadcast import FleetBroadcastError

    cause = CorePluginBootError("tools plugin 'acme_tools' failed to import: boom")
    report = FleetResult(op="reload_config", reachable=True)
    exc = FleetBroadcastError("reload_config", report, cause)
    exc.__cause__ = cause  # the production raise sets this via ``from local_failure``

    resp = asyncio.run(error_envelope.fleet_broadcast_error_handler(http_request("POST", "/api/config/reload"), exc))
    assert resp.status_code == 500
    body = response_json(resp)
    assert body["error"] == "tools plugin 'acme_tools' failed to import: boom"
    assert body["report"]["op"] == "reload_config"


def test_fleet_broadcast_error_surfaces_a_route_collision_cause():
    # A direct reload door whose rebuild hit a cross-owner route collision wraps it as
    # FleetBroadcastError; the collision message (naming the remap remedy) plus the report
    # reach the caller, not the generic masked 500.
    from tai42_skeleton.app.bus.models import FleetResult
    from tai42_skeleton.app.route_registry.metadata import CrossOwnerRouteCollisionError
    from tai42_skeleton.operations._broadcast import FleetBroadcastError

    cause = CrossOwnerRouteCollisionError(
        "route GET /api/x (owner a) collides with GET /api/x (owner b) — "
        "one owner per route shape; remap the mount base to resolve"
    )
    report = FleetResult(op="reload_config", reachable=True)
    exc = FleetBroadcastError("reload_config", report, cause)
    exc.__cause__ = cause

    resp = asyncio.run(error_envelope.fleet_broadcast_error_handler(http_request("POST", "/api/config/reload"), exc))
    assert resp.status_code == 500
    body = response_json(resp)
    assert "remap the mount base to resolve" in body["error"]
    assert body["report"]["op"] == "reload_config"


@pytest.mark.parametrize(
    ("module", "error_type"),
    [
        ("tai42_kit.settings", "UnknownOwnedSettingError"),
        ("tai42_skeleton.app.boot_rules", "ConfigInvariantError"),
        ("tai42_skeleton.manifest.refusals", "InvalidManifestError"),
        ("tai42_skeleton.app.route_registry.metadata", "EpochRouteAuditError"),
    ],
)
def test_fleet_broadcast_error_surfaces_a_cause_written_for_the_caller(module: str, error_type: str):
    from tai42_skeleton.app.bus.models import FleetResult
    from tai42_skeleton.operations._broadcast import FleetBroadcastError

    cause = getattr(importlib.import_module(module), error_type)("what the start refused")
    cause.add_note("while loading the sample row")
    exc = FleetBroadcastError("reload_config", FleetResult(op="reload_config", reachable=True), cause)
    exc.__cause__ = cause

    resp = asyncio.run(error_envelope.fleet_broadcast_error_handler(http_request("POST", "/api/config/reload"), exc))
    assert resp.status_code == 500
    assert response_json(resp)["error"] == "what the start refused\nwhile loading the sample row"


_SCHEMA_REFUSAL = (
    "database schema is out of date — refusing to start: probe-store: 1 pending (0001_items.sql). "
    "Run 'tai db migrate' to apply the pending migrations, then try again."
)


_SPEC_REFUSAL = "invalid plugin spec packaged in distribution 'tai42-probe' at /site/tai42_probe/tai-plugin.yml: bad"


@pytest.mark.parametrize(
    ("error_type", "message"),
    [("SchemaOutOfDateError", _SCHEMA_REFUSAL), ("MigrationDiscoveryError", _SPEC_REFUSAL)],
)
def test_schema_gate_error_handler_surfaces_the_refusal(error_type: str, message: str):
    # A rebuild the schema gate refuses — a pending chain, or a chain it cannot resolve —
    # answers the refusal itself, never the generic masked 500.
    import tai42_kit.db

    exc = getattr(tai42_kit.db, error_type)(message)
    resp = asyncio.run(error_envelope.schema_gate_error_handler(http_request("POST", "/api/config/reload"), exc))
    assert resp.status_code == 500
    assert response_json(resp) == {"error": message}


def test_fleet_broadcast_error_surfaces_a_schema_refusal_cause():
    # A reload door's rebuild refused by the schema check is wrapped as FleetBroadcastError;
    # the refusal plus the fleet report reach the caller.
    from tai42_kit.db import SchemaOutOfDateError

    from tai42_skeleton.app.bus.models import FleetResult
    from tai42_skeleton.operations._broadcast import FleetBroadcastError

    cause = SchemaOutOfDateError(_SCHEMA_REFUSAL)
    report = FleetResult(op="reload_config", reachable=True)
    exc = FleetBroadcastError("reload_config", report, cause)
    exc.__cause__ = cause

    resp = asyncio.run(error_envelope.fleet_broadcast_error_handler(http_request("POST", "/api/manifest/replace"), exc))
    assert resp.status_code == 500
    body = response_json(resp)
    assert body["error"] == _SCHEMA_REFUSAL
    assert body["report"]["op"] == "reload_config"


def test_fleet_broadcast_error_masks_a_transport_cause():
    # A fleet-broadcast failure whose cause is NOT a plugin boot-abort — a bus transport error
    # naming internal hosts — keeps the generic masked 500 so internal detail never leaks.
    from tai42_skeleton.app.bus.models import FleetResult
    from tai42_skeleton.operations._broadcast import FleetBroadcastError

    cause = ConnectionError("cannot reach redis at internal-host:6379")
    report = FleetResult(op="reload_config", reachable=False, error="ConnectionError")
    exc = FleetBroadcastError("reload_config", report, cause)
    exc.__cause__ = cause

    resp = asyncio.run(error_envelope.fleet_broadcast_error_handler(http_request("POST", "/api/config/reload"), exc))
    assert resp.status_code == 500
    body = response_json(resp)
    assert body["error"] == "Internal Server Error"
    assert "internal-host" not in bytes(resp.body).decode()


def _writer_restarting_roll() -> Any:
    """A roll that restarted serve-b and arms the writer's own exit: its reload failed, its state unknown."""
    from tai42_skeleton.app.bus.models import WorkerIdentity, WorkerKind
    from tai42_skeleton.app.recycle import RECYCLED, RecycleReport, RecycleRow
    from tai42_skeleton.config.recycle_policy import RecycleDecision, RecycleReason, ReportedKeys
    from tai42_skeleton.config.recycle_roll import RollOutcome

    decision = RecycleDecision(
        writer=WorkerIdentity(name="serve-a", kind=WorkerKind.serve, pid=1, generation=3),
        reported={"serve-b": ReportedKeys(generation=1, keys=("TAI_BUS_HEARTBEAT_TTL",))},
        unconfirmed={},
        clean=frozenset({"serve-c"}),
        writer_reason=RecycleReason(unknown="its reload reported failed"),
        withheld={},
        addressed=None,
        report_unreachable=False,
    )
    recycle = RecycleReport(
        rows=[
            RecycleRow(
                name="serve-b", kind="serve", generation_before=1, status=RECYCLED, keys=["TAI_BUS_HEARTBEAT_TTL"]
            )
        ]
    )
    return RollOutcome(decision=decision, recycle=recycle, awaiting_respawn=[], self_exit_armed=True)


@pytest.mark.parametrize(
    "cause",
    [CorePluginBootError("tools plugin 'acme_tools' failed to import: boom"), ConnectionError("internal-host:6379")],
    ids=["operator-facing", "masked"],
)
def test_fleet_broadcast_error_carries_the_roll_it_ran(cause: Exception):
    # A reload whose own local reload failed still restarted the drifted siblings: the error reply
    # carries that roll and the verdict.
    from tai42_skeleton.app.bus.models import FleetResult
    from tai42_skeleton.operations._broadcast import FleetBroadcastError

    exc = FleetBroadcastError("reload_config", FleetResult(op="reload_config", reachable=True), cause)
    exc.__cause__ = cause
    exc.roll = _writer_restarting_roll()

    resp = asyncio.run(error_envelope.fleet_broadcast_error_handler(http_request("POST", "/api/config/reload"), exc))

    assert resp.status_code == 500
    body = response_json(resp)
    assert [(line["name"], line["status"]) for line in body["recycle"]["recycle"]] == [
        ("serve-b", "recycled"),
        ("serve-a", "self-deferred"),
    ]
    assert body["recycle"]["skipped"] == ["serve-c"]
    assert body["awaiting_respawn"] == []
    assert "internal-host" not in bytes(resp.body).decode()


_RESTORED = "the previous plugin environment was restored"


def test_core_plugin_boot_error_handler_renders_the_notes_after_the_reason():
    exc = CorePluginBootError("tools plugin 'acme_tools' failed to import: boom")
    exc.add_note(_RESTORED)
    resp = asyncio.run(
        error_envelope.core_plugin_boot_error_handler(http_request("POST", "/api/marketplace/install"), exc)
    )
    assert response_json(resp) == {"error": f"tools plugin 'acme_tools' failed to import: boom\n{_RESTORED}"}


def test_schema_gate_error_handler_renders_the_notes_after_the_refusal():
    from tai42_kit.db import SchemaOutOfDateError

    exc = SchemaOutOfDateError(_SCHEMA_REFUSAL)
    exc.add_note(_RESTORED)
    resp = asyncio.run(error_envelope.schema_gate_error_handler(http_request("POST", "/api/marketplace/install"), exc))
    assert response_json(resp) == {"error": f"{_SCHEMA_REFUSAL}\n{_RESTORED}"}


def test_fleet_broadcast_error_renders_the_notes_of_the_cause_and_of_the_broadcast_error():
    # The unwind notes the raised FleetBroadcastError; its cause may carry notes of its own.
    from tai42_skeleton.app.bus.models import FleetResult
    from tai42_skeleton.operations._broadcast import FleetBroadcastError

    cause = CorePluginBootError("tools plugin 'acme_tools' failed to import: boom")
    cause.add_note("cause context")
    report = FleetResult(op="reload_config", reachable=True)
    exc = FleetBroadcastError("reload_config", report, cause)
    exc.__cause__ = cause
    exc.add_note(_RESTORED)

    resp = asyncio.run(
        error_envelope.fleet_broadcast_error_handler(http_request("POST", "/api/marketplace/install"), exc)
    )
    body = response_json(resp)
    assert body["error"] == f"tools plugin 'acme_tools' failed to import: boom\ncause context\n{_RESTORED}"
    assert body["report"]["op"] == "reload_config"


def test_internal_error_handler_survives_unstampable_exception():
    # S1: a future exception that cannot accept the id stamp — here a read-only
    # ``error_id`` property, whose assignment raises AttributeError — must not make
    # the stamp raise INSIDE the last-resort handler and defeat the uniform-500 net.
    # The id already rides the body and the log line, so a failed stamp is harmless.
    class _UnstampableError(Exception):
        @property
        def error_id(self) -> str:  # read-only: ``exc.error_id = ...`` raises AttributeError
            return "sealed"

    exc = _UnstampableError("boom")
    resp = asyncio.run(error_envelope.internal_error_handler(http_request("GET", "/api/x"), exc))
    assert resp.status_code == 500
    body = response_json(resp)
    assert body == {"error": "Internal Server Error", "error_id": body["error_id"]}
    assert body["error_id"]  # a non-empty correlation id still reaches the client
    assert exc.error_id == "sealed"  # the failed stamp was suppressed, not raised


def test_remove_tool_forwards():
    a = _fresh()
    mcp = a._serving_core._fast_mcp = MagicMock()
    a.tools.remove_tool("t")
    mcp.local_provider.remove_tool.assert_called_once_with("t")


# -- registration decorators (no manifest needed) -----------------------------


def test_middleware_decorator_class_and_factory():
    a = _fresh()

    @a.http.middleware
    class _DirectMw:
        pass

    @a.http.middleware(option=1)
    class _FactoryMw:
        pass

    classes = [mw.cls for mw in a._http_surface._middlewares]
    assert _DirectMw in classes
    assert _FactoryMw in classes


def test_rate_limit_middleware_registered_at_construction():
    # The public-route flood limiter is always on: registered in __init__, not left
    # to a manifest opt-in an operator could forget.
    a = _fresh()
    classes = [mw.cls for mw in a._http_surface._middlewares]
    assert RateLimitMiddleware in classes


def test_middleware_direct_call_with_options():
    a = _fresh()

    class _Mw:
        pass

    # Direct-call form with options: the class is returned unchanged and the
    # recorded Middleware entry carries the option.
    assert a.http.middleware(_Mw, option=1) is _Mw
    entry = next(mw for mw in a._http_surface._middlewares if mw.cls is _Mw)
    assert entry.kwargs == {"option": 1}


def test_one_middleware_class_registered_twice_runs_twice_in_order():
    a = _fresh()

    class _Tagging:
        pass

    a.http.middleware(_Tagging, tag="first")
    a.http.middleware(_Tagging, tag="second")

    assert [mw.kwargs for mw in a._http_surface._middlewares if mw.cls is _Tagging] == [
        {"tag": "first"},
        {"tag": "second"},
    ]


def test_register_backend_direct_and_decorator():
    a = _fresh()

    class _B1:
        pass

    a.backends.register_backend(_B1)
    assert isinstance(a.backends.backend, _B1)

    class _B2:
        pass

    # Decorator form: register_backend(cls) is exactly what ``@`` applies, and it
    # returns the class unchanged. Keeping _B2 as the class name (instead of
    # rebinding it via ``@``) preserves its ``type`` for the isinstance check.
    assert a.backends.register_backend(_B2) is _B2
    assert isinstance(a.backends.backend, _B2)


def test_register_monitoring_builds_and_installs():
    a = _fresh()
    built = MagicMock()
    with patch.object(monitoring_registry, "init_monitoring") as init:

        @a.monitoring.register_monitoring
        def _builder():
            return built

    init.assert_called_once_with(built)


def test_register_storage_forwards_to_registry():
    a = _fresh()
    a._serving_core._storage_registry = registry = MagicMock()
    a.storage.register_storage(_Storage)
    registry.register_storage.assert_called_once_with(_Storage)


def test_register_connector_forwards_to_engine_registry():
    a = _fresh()
    with patch("tai42_skeleton.connectors.providers.registry.register_connector") as reg:
        a.connectors.register_connector(sentinel.descriptor)
    reg.assert_called_once_with(sentinel.descriptor)


def test_token_store_property_forwards():
    a = _fresh()
    with patch("tai42_skeleton.app.connectors_facet.token_store", return_value="the-store"):
        assert a.connectors.token_store == "the-store"


def test_resource_manager_caches_instance():
    a = _fresh()
    # A string sentinel stands in for a built ResourceManager: the property must
    # return the cached object unchanged, so the concrete class is not needed.
    a._resource_manager_cache = cast("ResourceManager", "cached")
    assert a.storage.resource_manager == "cached"

    b = _fresh()
    b._serving_core._storage_registry = MagicMock()
    with patch.object(server_module, "ResourceManager", return_value="built") as rm:
        assert b.storage.resource_manager == "built"
    rm.assert_called_once()
    args, kwargs = rm.call_args
    assert args == (b._storage_registry.provider,)
    assert kwargs.keys() == {
        "on_evicted",
        "held_templates",
        "held_alone",
        "stored_uses",
        "deployment_media_id",
        "load_served_media",
        "stored_ids_starting_with",
    }
    assert kwargs["on_evicted"] == b._fire_template_evicted
    assert kwargs["held_alone"] is agent_holders_of
    # Every stored id a render or a source load reads is the stored file kind's use check.
    assert kwargs["stored_uses"] is StoredFileUses
    assert kwargs["deployment_media_id"] is deployment_media_id
    assert kwargs["load_served_media"] is load_served_media
    assert kwargs["stored_ids_starting_with"] is stored_ids_starting_with

    # The held gather reads the registry of the serving epoch current at delete time,
    # not the one present when the manager was built.
    epoch_registry = MagicMock()
    epoch_registry.held_templates = AsyncMock(return_value={"t-1": ["holder"]})
    b._serving_core._template_delete_referee_registry = epoch_registry
    assert asyncio.run(kwargs["held_templates"]()) == {"t-1": ["holder"]}
    epoch_registry.held_templates.assert_awaited_once_with()


def test_extension_decorator_noops_registration_into_registry():
    a = _fresh()

    @a.extensions.extension(kind=ExtensionKind.WRAPPER, name="x")
    def _ext(func, name, desc):
        return func

    assert a._extension_registry.get_extension("x") is _ext
    assert a._extension_registry.get_kind("x") is ExtensionKind.WRAPPER


def test_extension_decorator_direct_callable_form():
    a = _fresh()

    def _ext(func, name, desc):
        return func

    # Passing the callable positionally still registers it (default name).
    a.extensions.extension(_ext, kind=ExtensionKind.TRANSFORMER)
    assert a._extension_registry.get_extension("_ext") is _ext


def test_tool_decorator_noop_without_manifest():
    a = _fresh()  # _manifest is None

    @a.tools.tool
    def fn():
        return 1

    # No manifest -> the decorator returns the function unbound.
    assert fn() == 1


def test_tool_registry_info_forwarders():
    a = _fresh()
    a._tool_registry = MagicMock()
    a.tools.register_tool_info("i", [["ext"]])
    a._tool_registry.register_tool.assert_called_once_with("i", [["ext"]])
    a.tools.unregister_tool_info("i")
    a._tool_registry.unregister_tool.assert_called_once_with("i")
    a.tools.unregister_tool_base("b")
    a._tool_registry.unregister_tool_base.assert_called_once_with("b")


# -- run_tool / get_client_tools guards (patched lookups) ---------------------


@pytest.mark.usefixtures("as_the_platform")
def test_run_tool_rejects_non_function_tool():
    a = _fresh()
    a._manifest = Manifest()
    a._tool_binding.get_tool = AsyncMock(return_value=MagicMock(meta=None))  # not a FunctionTool
    with tai42_app.bound(a), pytest.raises(RuntimeError, match="no callable body"):
        asyncio.run(a.tools.run_tool("k", {}))


def test_unknown_tool_error_is_a_plain_exception_outside_the_operation_family():
    # The run-any-tool doors (``run_tool``, the four schedule doors) are written against
    # exactly this: they catch ``UnknownToolError`` FIRST and ``OperationError`` after it.
    # Were ``UnknownToolError`` an ``OperationError``, that ordering would be the only
    # thing keeping the name discrimination alive — reorder the handlers and an unknown
    # tool would silently pass through as "the tool's own typed answer". Were it a
    # ``RuntimeError`` again, a broad ``except RuntimeError`` elsewhere would swallow it.
    # "Plain" is the whole guarantee: it inherits ``Exception`` DIRECTLY and nothing else,
    # so no base it does not name can put it back inside a family a door catches.
    assert UnknownToolError.__bases__ == (Exception,)
    assert not issubclass(UnknownToolError, OperationError)
    assert not issubclass(UnknownToolError, RuntimeError)


def test_get_tool_missing_raises():
    a = _fresh()
    mcp = a._serving_core._fast_mcp = MagicMock()
    mcp.get_tool = AsyncMock(return_value=None)
    with pytest.raises(UnknownToolError, match="No such tool"):
        asyncio.run(a.tools.get_tool("ghost"))


def test_get_client_tools_unknown_name_raises():
    a = _fresh()
    a._tool_binding.get_tools = AsyncMock(return_value={})
    with pytest.raises(UnknownToolError, match="No such tool"):
        asyncio.run(a.tools.get_client_tools(["missing"]))


def test_get_client_tools_non_branchable_tool_raises():
    a = _fresh()
    # A tool that is neither a FunctionTool nor a PresetTool has no callable
    # body to branch/expose, so resolving its client runnable raises loudly.
    a._tool_binding.get_tools = AsyncMock(return_value={"t": MagicMock()})
    with pytest.raises(TypeError, match="as a client tool: expected a FunctionTool or PresetTool"):
        asyncio.run(a.tools.get_client_tools())


# -- started-app integration --------------------------------------------------


@pytest.mark.usefixtures("as_the_platform")
def test_started_app_tool_extension_and_client_tools():
    manifest = Manifest.model_validate(
        {
            "extensions_modules": ["tests.app._fixtures.ext_mod"],
            "tools": [
                {
                    "title": "fxt",
                    "module": "tests.app._fixtures.extended_tools",
                    "include": ["shout"],
                    "extensions": {"shout": [["loud"]]},
                },
            ],
        }
    )

    async def run():
        async with app.app_context(manifest):
            tools = await app.tools.get_tools()
            # base + extension-branched tool both bound
            assert {"shout", "shout_loud"} <= set(tools)
            # extension listing
            assert {"name": "loud", "kind": "wrapper", "multiple": True, "config_schema": None} in (
                app.extensions.available_extensions()
            )
            # extension-branched run
            assert await app.tools.run_tool("shout_loud", {"text": "hi"}) == "HI"
            # tool_title resolves from the manifest
            tool = await app.tools.get_tool("shout")
            assert isinstance(tool, FunctionTool)  # callable body lives on FunctionTool
            assert isinstance(app.tools.tool_title(tool.fn), str)
            # client-tool handles build for a selected name
            client_tools = await app.tools.get_client_tools(["shout"])
            assert [t.name for t in client_tools] == ["shout"]
            # live_manifest is available once started
            assert isinstance(app.admin.live_manifest, dict)

    asyncio.run(run())


def test_stacked_extensions_compose_descriptions():
    # A single stacked combo ``[first, second]`` chains two WRAPPER extensions.
    # The binder must carry the running description forward, so the second
    # extension composes on the first's output — not the original tool description.
    manifest = Manifest.model_validate(
        {
            "extensions_modules": ["tests.app._fixtures.ext_chain"],
            "tools": [
                {
                    "title": "fxt",
                    "module": "tests.app._fixtures.extended_tools",
                    "include": ["shout"],
                    "extensions": {"shout": [["first", "second"]]},
                },
            ],
        }
    )

    async def run():
        async with app.app_context(manifest):
            tools = await app.tools.get_tools()
            assert "shout_first_second" in tools
            tool = await app.tools.get_tool("shout_first_second")
            assert tool.description == "Return the text. | first | second"

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_force_binds_tool_outside_manifest():
    async def run():
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            def forced_tool(x: int) -> int:
                """A forcibly-bound tool."""
                return x * 2

            tools = await app.tools.get_tools()
            assert "forced_tool" in tools
            assert await app.tools.run_tool("forced_tool", {"x": 3}) == 6

    asyncio.run(run())


def test_tool_with_explicit_description_overrides_docstring():
    # An explicit ``description=`` must bind cleanly (no TypeError from passing
    # it twice) and win over the function docstring on the bound tool.
    async def run():
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True, description="Explicit description.")
            def described_tool(x: int) -> int:
                """Docstring that must not become the description."""
                return x

            tool = await app.tools.get_tool("described_tool")
            assert tool.description == "Explicit description."

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_toolkit_binds_adapted_tools():
    manifest = Manifest.model_validate(
        {"tools": [{"title": "widgets", "module": "tests.app._fixtures.toolkit_mod", "include": ["widgets_echo"]}]}
    )

    async def run():
        async with app.app_context(manifest):
            tools = await app.tools.get_tools()
            assert "widgets_echo" in tools
            assert await app.tools.run_tool("widgets_echo", {"value": 5}) == 5

    asyncio.run(run())


@pytest.mark.usefixtures("door_context", "as_the_platform")
def test_a_branch_is_named_after_its_extension_whatever_the_factory_names_it():
    manifest = Manifest.model_validate(
        {
            "extensions_modules": ["tests.app._fixtures.ext_samename"],
            "tools": [
                {
                    "title": "fxt",
                    "module": "tests.app._fixtures.extended_tools",
                    "include": ["shout"],
                    "extensions": {"shout": [["samename"]]},
                }
            ],
        }
    )

    async def run():
        async with app.app_context(manifest):
            assert {"shout", "shout_samename"} <= set(await app.tools.get_tools())
            assert await app.tools.run_tool("shout_samename", {"text": "hi"}) == "hi"

    asyncio.run(run())


def _fake_mcp_tool(name):
    return type(
        "_FakeMcpTool",
        (),
        {
            "name": name,
            "description": name,
            "inputSchema": {"type": "object", "properties": {}},
            "outputSchema": {},
            "title": None,
            "annotations": None,
            "icons": None,
        },
    )()


def test_mcp_tools_binds_probed_tool(monkeypatch):
    cfg = TaiMCPConfig(title="probed", include=[], config=MCPConfig(type="http", url="http://x/mcp"))
    monkeypatch.setattr(app, "_probe_mcp", AsyncMock(return_value=[_fake_mcp_tool("ping")]))

    async def run():
        async with app.app_context(Manifest.model_validate({"mcp": [cfg.model_dump()]})):
            assert "probed__ping" in await app.tools.get_tools()

    asyncio.run(run())


def test_mcp_tools_skips_excluded_tool(monkeypatch):
    # Two probed tools; the manifest excludes one by its normalized name, so
    # ``mcp_tools`` skips binding it (the should_include_mcp_tool false branch).
    cfg = TaiMCPConfig(title="ex", include=[], exclude=["ex__ping2"], config=MCPConfig(type="http", url="http://x/mcp"))
    monkeypatch.setattr(app, "_probe_mcp", AsyncMock(return_value=[_fake_mcp_tool("ping"), _fake_mcp_tool("ping2")]))

    async def run():
        async with app.app_context(Manifest.model_validate({"mcp": [cfg.model_dump()]})):
            tools = await app.tools.get_tools()
            assert "ex__ping" in tools
            assert "ex__ping2" not in tools

    asyncio.run(run())
