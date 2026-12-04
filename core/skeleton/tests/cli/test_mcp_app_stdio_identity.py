"""The stdio serve: who a ``tools/call`` it handles runs as.

The real app is served through :func:`serve_stdio` and FastMCP's stdio transport; only the process's
pipes are replaced by in-memory streams an MCP client session drives. Each outermost run's row is
captured at the runs-index chokepoint with the door's deposited context.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import anyio
import fastmcp.server.mixins.transport as fastmcp_transport
import pytest
from mcp import ClientSession
from mcp.shared.memory import create_client_server_memory_streams
from mcp.types import CallToolResult, TextContent
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.cli.mcp_app as mcp_app
from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.runs.chokepoint import RunRecord
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.tools import dispatch_scope as dispatch_scope_module

_TOOL = "shout"


def _manifest() -> Manifest:
    return Manifest.model_validate(
        {
            "tools": [{"title": "fxt", "module": "tests.app._fixtures.extended_tools", "include": [_TOOL]}],
            "default_routers": "none",
        }
    )


@pytest.fixture
def access_control_off(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with monkeypatch.context() as patched:
        patched.setenv("ACCESS_CONTROL_ENABLE", "false")
        reset_all_settings()
        yield
    reset_all_settings()


@pytest.fixture
def access_control_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with monkeypatch.context() as patched:
        patched.setenv("ACCESS_CONTROL_ENABLE", "true")
        reset_all_settings()
        yield
    reset_all_settings()


@pytest.fixture
def recorded_runs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Each outermost run's row fields, with the ``actor`` of the door context deposited for it."""
    rows: list[dict[str, Any]] = []

    @asynccontextmanager
    async def _record(**fields: Any) -> AsyncIterator[RunRecord]:
        deposited = current_state_context()
        rows.append({**fields, "actor": deposited.actor if deposited is not None else None})
        yield RunRecord()

    monkeypatch.setattr(dispatch_scope_module, "record_outermost_run", _record)
    return rows


async def _call_over_stdio(monkeypatch: pytest.MonkeyPatch, name: str, arguments: dict[str, Any]) -> CallToolResult:
    """Serve the app over stdio, call ``name`` from a client on its pipes, then close the pipes."""
    async with create_client_server_memory_streams() as (client_streams, server_streams):

        @asynccontextmanager
        async def _pipes() -> AsyncIterator[Any]:
            yield server_streams

        monkeypatch.setattr(fastmcp_transport, "stdio_server", _pipes)
        async with anyio.create_task_group() as serving:
            serving.start_soon(mcp_app.serve_stdio, app, _manifest())
            async with ClientSession(*client_streams) as client:
                await client.initialize()
                result = await client.call_tool(name, arguments)
            await client_streams[1].aclose()
    return result


@pytest.mark.usefixtures("access_control_off")
async def test_with_access_control_off_a_stdio_call_runs_as_the_deployment(
    monkeypatch: pytest.MonkeyPatch, recorded_runs: list[dict[str, Any]]
) -> None:
    result = await _call_over_stdio(monkeypatch, _TOOL, {"text": "hi"})

    assert not result.isError
    [row] = recorded_runs
    assert (row["door"], row["principal"], row["key"], row["actor"]) == ("mcp", "deployment", None, "deployment")


@pytest.mark.usefixtures("access_control_on")
async def test_with_access_control_on_a_stdio_call_binds_nothing_and_is_refused(
    monkeypatch: pytest.MonkeyPatch, recorded_runs: list[dict[str, Any]]
) -> None:
    result = await _call_over_stdio(monkeypatch, _TOOL, {"text": "hi"})

    assert result.isError
    [text] = result.content
    assert isinstance(text, TextContent)
    assert text.text == "access denied: no caller identity for an external tool dispatch"
    assert recorded_runs == []
