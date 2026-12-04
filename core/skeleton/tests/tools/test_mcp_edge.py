"""The MCP ``tools/call`` edge is a door into the one ``run_tool`` seam — through test-only tools.

A call over the edge is gated, admitted at its door and recorded on the runs index exactly as an
in-process dispatch is; a refusal of the seam is the edge's tool error of the same words.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import pytest
from fastmcp import Client
from tai42_contract.app import tai42_app
from tests.app._fixtures.fenced_runs import FENCED_RUNS

import tai42_skeleton.operations._authority as authority
from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.binding.surface import remove_surface_tool
from tai42_skeleton.tools.mcp_edge import McpToolEdgeMiddleware

from .._fakes.access_control_gate import set_access_control
from .._fakes.sub_mcp_servers import build_sub_mcp_server

tai42_app.bind(app)

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "as_the_platform")


@pytest.fixture(autouse=True)
def _clean_server():
    async def _clear() -> None:
        provider = app._fast_mcp.local_provider
        for tool in list(await provider.list_tools()):
            remove_surface_tool(app._fast_mcp, tool.name)

    asyncio.run(_clear())
    FENCED_RUNS.clear()
    yield
    asyncio.run(_clear())


class _SpyRuns:
    def __init__(self) -> None:
        self.starts: list[dict[str, Any]] = []
        self.outcomes: list[str] = []

    async def insert_start(self, run_id: str, **fields: Any) -> None:
        self.starts.append(fields)

    async def update_outcome(self, run_id: str, outcome: str, ended_at: str, **_fields: Any) -> None:
        self.outcomes.append(outcome)


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> _SpyRuns:
    import tai42_skeleton.runs.chokepoint as chokepoint

    spy = _SpyRuns()
    monkeypatch.setattr(chokepoint, "component_store_configured", lambda _c: True)
    monkeypatch.setattr(chokepoint, "get_run_index_store", lambda: spy)
    monkeypatch.setattr(chokepoint, "_safe_trace_id", lambda: None)
    return spy


@dataclass
class _Caller:
    is_admin: bool


def _manifest() -> Manifest:
    return Manifest.model_validate({"tools": [{"title": "run-kinds", "module": "tests.app._fixtures.run_kind_tools"}]})


def _call(name: str, arguments: dict[str, Any]) -> Any:
    async def run() -> Any:
        async with app.app_context(_manifest()), Client(app._fast_mcp) as client:
            return await client.call_tool(name, arguments, raise_on_error=False)

    return asyncio.run(run())


@pytest.mark.parametrize(("tool", "kind"), [("plain_job", "tool"), ("model_job", "model-call")])
def test_an_mcp_call_is_one_outermost_dispatch_recorded_under_the_mcp_door(
    runs: _SpyRuns, monkeypatch: pytest.MonkeyPatch, tool: str, kind: str
):
    _admin_is(monkeypatch, True)
    result = _call(tool, {"q": "x"})
    assert result.is_error is False
    assert [(start["kind"], start["door"]) for start in runs.starts] == [(kind, "mcp")]
    assert runs.outcomes == ["success"]


def test_an_mcp_call_of_a_fenced_tool_by_a_non_administrator_is_the_gate_refusal(monkeypatch: pytest.MonkeyPatch):
    async def non_admin() -> _Caller:
        return _Caller(is_admin=False)

    monkeypatch.setattr(authority, "resolve_caller", non_admin)
    result = _call("fenced_job", {"q": "x"})
    assert result.is_error is True
    assert result.content[0].text == "tool 'fenced_job' is fenced and may be run only by an administrator"
    assert FENCED_RUNS == []


def test_an_mcp_call_of_a_fenced_tool_by_an_administrator_runs(monkeypatch: pytest.MonkeyPatch):
    async def admin() -> _Caller:
        return _Caller(is_admin=True)

    monkeypatch.setattr(authority, "resolve_caller", admin)
    result = _call("fenced_job", {"q": "x"})
    assert result.is_error is False
    assert FENCED_RUNS == ["x"]


# -- the caller's reach on a tool listing --------------------------------------


def _admin_is(monkeypatch: pytest.MonkeyPatch, is_admin: bool) -> None:
    async def caller() -> _Caller:
        return _Caller(is_admin=is_admin)

    monkeypatch.setattr(authority, "resolve_caller", caller)


def _listed_over_mcp() -> set[str]:
    async def run() -> set[str]:
        async with app.app_context(_manifest()), Client(app._fast_mcp) as client:
            return {tool.name for tool in await client.list_tools()}

    return asyncio.run(run())


@pytest.mark.parametrize(("is_admin", "listed"), [(False, False), (True, True)])
def test_mcp_tools_list_answers_the_fenced_tool_to_an_administrator_alone(
    monkeypatch: pytest.MonkeyPatch, is_admin: bool, listed: bool
):
    _admin_is(monkeypatch, is_admin)
    names = _listed_over_mcp()
    assert "plain_job" in names
    assert ("fenced_job" in names) is listed


def test_the_tools_list_route_answers_the_callers_reach(monkeypatch: pytest.MonkeyPatch):
    from tai42_skeleton.operations.tools import list_tools

    _admin_is(monkeypatch, False)

    async def run() -> list[str]:
        async with app.app_context(_manifest()):
            return await list_tools()

    names = asyncio.run(run())
    assert "plain_job" in names
    assert "fenced_job" not in names


@pytest.mark.parametrize(("is_admin", "listed"), [(False, False), (True, True)])
def test_the_projected_tools_of_a_global_tool_run_door_answer_the_callers_reach(
    monkeypatch: pytest.MonkeyPatch, is_admin: bool, listed: bool
):
    from tai42_skeleton.access_control.projection import _project_tools
    from tai42_skeleton.routers.paths import TOOL_RUNS_PATH

    _admin_is(monkeypatch, is_admin)

    async def run() -> list[str]:
        async with app.app_context(_manifest()):
            return await _project_tools({("POST", TOOL_RUNS_PATH)}, [])

    names = asyncio.run(run())
    assert "plain_job" in names
    assert ("fenced_job" in names) is listed


@pytest.mark.parametrize(("is_admin", "listed"), [(False, False), (True, True)])
def test_the_tags_and_schema_listings_answer_the_callers_reach(
    monkeypatch: pytest.MonkeyPatch, is_admin: bool, listed: bool
):
    from tai42_skeleton.operations.errors import NotFoundError
    from tai42_skeleton.operations.tools import tool_schema, tool_tags, tools_schema

    _admin_is(monkeypatch, is_admin)

    async def run() -> tuple[set[str], set[str]]:
        async with app.app_context(_manifest()):
            tagged = {entry["name"] for entry in await tool_tags()}
            schemas = set(await tools_schema())
            if listed:
                assert (await tool_schema("fenced_job"))["description"] is not None
            else:
                with pytest.raises(NotFoundError, match=r"^Tool 'fenced_job' not registered$"):
                    await tool_schema("fenced_job")
            return tagged, schemas

    tagged, schemas = asyncio.run(run())
    assert "plain_job" in tagged
    assert "plain_job" in schemas
    assert ("fenced_job" in tagged) is listed
    assert ("fenced_job" in schemas) is listed


def test_a_preset_the_caller_may_not_use_is_left_out_of_the_listing(monkeypatch: pytest.MonkeyPatch):
    from tai42_skeleton.tools.dispatch_gate import tools_in_reach

    _admin_is(monkeypatch, True)

    async def none_usable() -> set[str]:
        return set()

    monkeypatch.setattr("tai42_skeleton.operations.presets.ownership.usable_preset_names", none_usable)

    async def run() -> set[str]:
        async with app.app_context(_manifest()):
            await app.preset_manager.register("saved_plain", "plain_job", {}, [], "d")
            return await tools_in_reach(app, ["plain_job", "saved_plain"])

    assert asyncio.run(run()) == {"plain_job"}


def test_with_access_control_on_and_no_identity_bound_the_reach_is_empty_and_no_caller_is_resolved(
    monkeypatch: pytest.MonkeyPatch,
):
    from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
    from tai42_skeleton.tools.dispatch_gate import tools_in_reach

    set_access_control(monkeypatch, enable=True)

    async def no_caller_to_resolve() -> _Caller:
        raise AssertionError("no caller is resolved for an empty reach")

    monkeypatch.setattr(authority, "resolve_caller", no_caller_to_resolve)

    async def run() -> set[str]:
        async with app.app_context(_manifest()):
            token = set_execution_identity(None)
            try:
                return await tools_in_reach(app, ["plain_job", "fenced_job"])
            finally:
                reset_execution_identity(token)

    assert asyncio.run(run()) == set()


def test_mcp_tool_edge_middleware_installed_on_main_server() -> None:
    # The MCP ``tools/call`` edge sends every call through the ``run_tool`` seam; the guard is
    # that the main server carries the edge middleware, so no MCP-invoked tool can slip past
    # the runs-index row + trace root.
    assert any(isinstance(m, McpToolEdgeMiddleware) for m in app._fast_mcp.middleware)


def test_mcp_tool_edge_middleware_installed_on_sub_mcp_app(built_sub_mcp_servers: list[Any]) -> None:
    """Every sub-MCP FastMCP built by ``_build_sub_app`` carries ``McpToolEdgeMiddleware``
    (the main server's middleware never reaches a sub-mount), so a preset reached through
    a mount arms the same run lifecycle."""
    manifest = Manifest.model_validate(
        {"tools": [{"title": "fxt", "module": "tests.app._fixtures.plain_tools", "include": ["greet"]}]}
    )

    async def run() -> None:
        async with app.app_context(manifest):
            await build_sub_mcp_server("http_svc", ["greet"])

    asyncio.run(run())

    assert built_sub_mcp_servers, "no sub-MCP FastMCP was built"
    assert any(
        any(isinstance(m, McpToolEdgeMiddleware) for m in server.middleware) for server in built_sub_mcp_servers
    ), "McpToolEdgeMiddleware not installed on any sub-MCP app"
