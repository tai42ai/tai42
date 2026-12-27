"""End-to-end: a fixture operation becomes a route + a spec entry + a projected
MCP tool that an extension wraps and ``tai tools run`` (``app.tools.run_tool``)
dispatches — and survives a reload with its MCP tool edge intact."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tai42_skeleton.app import epoch as epoch_module
from tai42_skeleton.app.instance import app
from tai42_skeleton.app.route_registry import load_api_routes
from tai42_skeleton.authz.resolver import resolve_dispatch
from tai42_skeleton.cli.openapi import build_openapi_spec
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.registry import operation_registry
from tai42_skeleton.tools.mcp_edge import McpToolEdgeMiddleware

from .._fakes.mcp_surface import clean_server
from .._fakes.sub_mcp_servers import build_sub_mcp_server
from .._operation_faces import faced_operation
from ..app._fixtures.reload import reload_with

pytestmark = [pytest.mark.usefixtures("door_context"), pytest.mark.usefixtures(clean_server.__name__)]


def _manifest() -> Manifest:
    return Manifest.model_validate(
        {
            "routers_modules": ["tests.operations._fixtures.sample_router"],
            "extensions_modules": ["tests.app._fixtures.ext_kinds"],
            "api_tools": {"enabled": True, "extensions": {"sample_greet": [["argswrap"]]}},
            # "none" keeps the surface to just the sample router under test.
            "default_routers": "none",
        }
    )


@pytest.mark.usefixtures("as_the_platform")
def test_operation_projects_to_route_spec_and_tool():
    async def run():
        async with app.app_context(_manifest()):
            # Route recorded + in the /api surface.
            assert any(r.path == "/api/sample/greet" for r in load_api_routes())
            # Spec entry emitted.
            spec = build_openapi_spec()
            assert "/api/sample/greet" in spec["paths"]
            assert "post" in spec["paths"]["/api/sample/greet"]

            tools = await app.tools.get_tools()
            # Projected tool present.
            assert "sample_greet" in tools
            # The api_tools.extensions combo attached a branch to the projected op
            # (proving projection ran BEFORE extension wraps).
            assert "sample_greet_argswrap" in tools

            # Runnable via the tool-run path.
            result = await app.tools.run_tool("sample_greet", {"name": "ann"})
            assert result == {"greeting": "hello ann"}
            branch = await app.tools.run_tool("sample_greet_argswrap", {"name": "bea"})
            assert branch == {"greeting": "hello bea"}

    asyncio.run(run())


def test_projection_and_authz_survive_reload():
    async def run():
        async with app.app_context(_manifest()):
            assert "sample_greet" in await app.tools.get_tools()
            assert any(isinstance(m, McpToolEdgeMiddleware) for m in app._fast_mcp.middleware)

            # A reload re-runs start() (projection + the resets); run it on a worker
            # thread through the gate exactly as production does.
            await reload_with(app, _manifest())

            tools = await app.tools.get_tools()
            assert "sample_greet" in tools
            assert "sample_greet_argswrap" in tools
            # The MCP tool edge is not dropped by a reload cycle.
            assert any(isinstance(m, McpToolEdgeMiddleware) for m in app._fast_mcp.middleware)

    asyncio.run(run())


def test_disabled_api_tools_projects_empty_surface():
    """With ``api_tools.enabled`` false the projection registers no tools — the
    disabled path is an empty PROJECTION, NOT an empty registry: the registry is
    fully repopulated at boot, and only the projection is gated off.

    The live tools are the four force-registered hidden mechanisms installed at startup: the
    conversations router's ``deliver_tool_completion`` for a parked TOOL turn, the sessions'
    ``session_answer`` continuation, and the model call's ``model_call_resume`` and
    ``model_call_deliver_chained``. They survive the api_tools toggle by design — mandatory
    mechanisms registered by their own startup hooks and not by the projection — so a resumed
    async turn's ``run_tool`` continuation still resolves with api_tools off."""

    async def run():
        async with app.app_context(Manifest.model_validate({"api_tools": {"enabled": False}})):
            tools = await app.tools.get_tools()
            hidden = {
                "deliver_tool_completion",
                "session_answer",
                "model_call_resume",
                "model_call_deliver_chained",
            }
            assert set(tools) == hidden
            for name in hidden:
                assert (tools[name].meta or {}).get("tai42/hidden") is True
            # The registry IS populated (the boot repopulate ran); the empty PROJECTION
            # surface is the ``enabled=False`` gate, not the absence of operations.
            assert "list_system_kinds" in operation_registry.face_names()
            assert operation_registry.projected_face("list_system_kinds") is None

    asyncio.run(run())


def test_disabled_api_tools_still_fires_the_completion_continuation_via_run_tool(monkeypatch):
    """A resumed async turn's completion continuation must still fire with api_tools off.

    The force-registered hidden ``deliver_tool_completion`` mechanism stays on the live
    surface when the projection is gated off, so ``run_tool`` — dispatched here under the
    parked run's stored (internal) execution identity, exactly as the resume driver fires
    it — resolves and dispatches it to the real body. The store's exactly-once dedup path
    (a record already committed for the completion id) returns without the delivery
    machine, keeping the focus on what is under test: the mechanism is fireable through
    ``run_tool`` with api_tools disabled. Unregistering it to empty the surface would
    strand every async turn that parked while api_tools was off."""
    from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
    from tai42_skeleton.authz.identity import INTERNAL_PRINCIPAL
    from tai42_skeleton.conversations import cache as cache_module
    from tai42_skeleton.conversations.managers.redis_conversations_manager import RedisConversationsManager
    from tai42_skeleton.conversations.settings import ConversationsSettings
    from tai42_skeleton.runs.chokepoint import delivery_fire

    class _AlreadyCommittedStore:
        async def get_record(self, completion_id: str) -> object:
            return object()

    async def run():
        async with app.app_context(Manifest.model_validate({"api_tools": {"enabled": False}})):
            manager = RedisConversationsManager(ConversationsSettings())
            manager.records = _AlreadyCommittedStore()  # type: ignore[assignment]  # the accessor serves the double
            monkeypatch.setattr(cache_module, "get_conversations_manager", lambda: manager)
            token = set_execution_identity(INTERNAL_PRINCIPAL)
            # The resume driver fires the address tool inside the platform's delivery-fire context;
            # without it the tool's delivery-authorisation guard refuses the fire.
            try:
                with delivery_fire("cmpl-x"):
                    out = await app.tools.run_tool(
                        "deliver_tool_completion",
                        {
                            "thread_id": "bridge:line:+15550002222",
                            "result": "hi",
                            "completion_id": "cmpl-x",
                            "route_name": "line",
                            "client_address": "+15550002222",
                            "inbound_kind": "message",
                            "target_name": "echo",
                        },
                    )
            finally:
                reset_execution_identity(token)
            assert out == {"message_id": "cmpl-x"}

    asyncio.run(run())


def _skeleton_manifest(**api_tools: Any) -> Manifest:
    """A manifest whose ONLY tool source is the operation projection: no builtin
    tool/agent/mcp modules named, ``api_tools`` enabled and curated by ``api_tools``, and the
    real skeleton system-kinds and tool-extensions routers mounted so the operations they serve project."""
    return Manifest.model_validate(
        {
            "routers_modules": ["tai42_skeleton.routers.system_kinds", "tai42_skeleton.routers.tool_extensions"],
            "api_tools": {"enabled": True, **api_tools},
            # "none" keeps the surface to just the routers under test.
            "default_routers": "none",
        }
    )


def test_skeleton_operation_projects_at_boot():
    """A REAL skeleton leaf operation is projected as an MCP tool after start()."""

    async def run():
        async with app.app_context(_skeleton_manifest()):
            tools = await app.tools.get_tools()

            # The real skeleton leaf op is on the projected MCP surface.
            assert "list_system_kinds" in tools
            assert tools["list_system_kinds"].tags == {"system"}
            # A safe GET carries no destructive hint.
            assert getattr(tools["list_system_kinds"].annotations, "destructiveHint", None) in (None, False)
            # A destructive skeleton op projects WITH the destructive hint.
            set_annotations = tools["set_tool_extensions"].annotations
            assert set_annotations is not None
            assert set_annotations.destructiveHint is True

            # The system-kinds router re-attached its template + method to the SAME
            # registered record the projection read — proving the repopulate ran
            # before the routers, so the record the projection and authz hold is the
            # one the route decorates.
            md = faced_operation(operation_registry, "list_system_kinds")
            assert md.route_template == "/api/system/kinds"
            assert md.http_method == "GET"

            # The tool-edge authorization governs the projected tool: the MCP edge is
            # installed and the tool name resolves back to its operation.
            assert any(isinstance(m, McpToolEdgeMiddleware) for m in app._fast_mcp.middleware)
            resolved = resolve_dispatch(
                "list_system_kinds",
                {},
                tool_registry=getattr(app, "_tool_registry", None),
                preset_manager=getattr(app, "preset_manager", None),
            )
            assert resolved is not None
            assert resolved.operation.name == "list_system_kinds"

    asyncio.run(run())


def test_skeleton_projection_survives_reload():
    """The skeleton op stays projected across a reload — the clear()+repopulate
    cycle re-registers it, so projection does not silently empty after a reload."""

    async def run():
        async with app.app_context(_skeleton_manifest()):
            assert "list_system_kinds" in await app.tools.get_tools()

            # A reload re-runs start() (clear + repopulate + projection) on a worker
            # thread through the gate exactly as production does.
            await reload_with(app, _skeleton_manifest())

            tools = await app.tools.get_tools()
            assert "list_system_kinds" in tools
            # The route template survived the reload on the re-registered record, so
            # the tool-edge authorization can still synthesize the concrete path.
            assert faced_operation(operation_registry, "list_system_kinds").route_template == "/api/system/kinds"
            # The MCP tool edge is not dropped by a reload cycle.
            assert any(isinstance(m, McpToolEdgeMiddleware) for m in app._fast_mcp.middleware)

    asyncio.run(run())


def test_a_reload_whose_api_tools_exclude_names_no_face_is_refused_and_the_live_epoch_keeps_serving():
    async def run():
        async with app.app_context(_skeleton_manifest()):
            live = epoch_module.current_epoch()

            with pytest.raises(ValueError, match=r"^api_tools\.exclude names no operation face: \['ghost'\]"):
                await reload_with(app, _skeleton_manifest(exclude=["ghost"]))

            assert epoch_module.current_epoch() is live
            assert "list_system_kinds" in await app.tools.get_tools()

    asyncio.run(run())


def _index_of(middleware, cls) -> int:
    for i, m in enumerate(middleware):
        if isinstance(m, cls):
            return i
    pytest.fail(f"{cls.__name__} middleware not found in the add-order")


def test_mcp_tool_edge_registered_innermost_on_main_and_sub_mcp(built_sub_mcp_servers: list[Any]):
    """The shared dispatch scope (run-attribution stamp, turn budget, invoked-tool deposit,
    and the preset row/trace root) is armed at the MCP tool-call edge: its middleware is
    installed on the main server AND on every sub-MCP mount, always LAST in the add-order.
    fastmcp runs ``reversed(self.middleware)``, so the last-added edge is the innermost — a
    rejected call arms no scope."""

    async def run():
        async with app.app_context(_manifest()):
            # Main server: the edge added last.
            main = app._fast_mcp.middleware
            assert _index_of(main, McpToolEdgeMiddleware) == len(main) - 1

            await build_sub_mcp_server("http_svc", ["sample_greet"])

    asyncio.run(run())

    # Every sub-MCP mount re-adds the MCP tool edge middleware (the main server's never reach a
    # sub-mount), last there too.
    assert built_sub_mcp_servers, "no sub-MCP FastMCP was built"
    for inst in built_sub_mcp_servers:
        assert _index_of(inst.middleware, McpToolEdgeMiddleware) == len(inst.middleware) - 1


def test_boot_with_no_checkpoint_store_reachable_builds_no_saver(monkeypatch):
    """A full boot on the shipped ``redis`` checkpoint default, with no store reachable, succeeds:
    boot builds no checkpoint saver (the store-format check runs at the first saver build, never
    at boot) and the sweep is projected for a later call."""
    from tai42_kit.llm.checkpoint import checkpoint_registry as registry_module
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT", "redis")
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_CONN_STRING", "redis://127.0.0.1:1/0")
    reset_all_settings()
    builds: list[str] = []

    async def _no_build(provider: str, conn_string: str | None):
        builds.append(provider)
        raise AssertionError("boot built a checkpoint saver")

    monkeypatch.setattr(registry_module, "create_checkpoint_resource", _no_build)

    async def run():
        async with app.app_context(Manifest.model_validate({"api_tools": {"enabled": True}})):
            assert "sweep_checkpoints" in await app.tools.get_tools()

    asyncio.run(run())
    assert builds == []
