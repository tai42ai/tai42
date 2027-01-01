"""Every tool call goes through the one ``run_tool`` seam, over the REAL edges.

The four call paths — a plain run-tool call, the client-tool handle an in-process agent
invokes, the MCP ``tools/call`` and the sub-MCP mount — each reach the seam: the call is one
outermost dispatch with one runs-index row under its door, and a nested call records nothing
of its own; the client-tool and sub-MCP rows carry the principal, the attempt and the usage the body
reported. The ambient invoked-tool seam ``current_tool_invocation()`` carries the invoked
tool's own name for the span of a call — populated over the MCP call edge, the in-process
``run_tool`` dispatch, AND the cross-process backend ``run_tool_sync_task`` dispatch — and
reads ``None`` where no tool is executing.

The fixture ``e2e_invocation_probe`` reports both: ``inside`` (the seam read from its own
body) and ``outside`` (the seam read on a bare thread that inherits no deposit — the
out-of-call ``None``)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL

from tai42_e2e.runs_index import row_of
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_runs import run_refused, run_result

from ._runs_scope_support import USAGE, USAGE_PROBE, assert_recorded

pytestmark = pytest.mark.needs("setting:tai42_e2e_fixtures.seams")


def _data(result: Any) -> dict:
    data = result.data if result.data is not None else result.structured_content
    assert isinstance(data, dict), f"unexpected probe shape: {data!r}"
    return data


async def test_seam_populated_over_mcp_edge_and_none_outside(seams_stack: TaiStack) -> None:
    async with seams_stack.mcp() as mcp:
        result = await mcp.call_tool("e2e_invocation_probe")
    data = _data(result)
    # The MCP call edge deposits the called tool's own name for the span of the call.
    assert data["inside"] == "e2e_invocation_probe", data
    # No deposit propagates to a bare thread — the seam reads its out-of-call None.
    assert data["outside"] is None, data


@pytest.mark.needs("probe-tools")
async def test_seam_populated_over_run_tool_path(seams_stack: TaiStack) -> None:
    async with seams_stack.mcp() as mcp:
        result = await mcp.call_tool(
            "run_tool",
            {"tool_name": "e2e_invocation_probe", "arguments": {}},
        )
    data = _data(result)
    # The in-process run_tool dispatch arms the seam for the DISPATCHED tool, so the probe
    # reads its own name (not the run_tool vehicle's) from inside its body.
    assert data["inside"] == "e2e_invocation_probe", data
    assert data["outside"] is None, data


@pytest.mark.needs("kind:backend", "probe-tools", "setting:extension:sync_task")
async def test_seam_populated_over_backend_dispatch(seams_stack: TaiStack) -> None:
    async with seams_stack.mcp() as mcp:
        result = await mcp.call_tool(
            "run_tool_sync_task",
            {"tool_name": "e2e_invocation_probe", "arguments": {}},
        )
    data = _data(result)
    # The cross-process backend dispatch runs the probe INSIDE the backend worker and still
    # arms the seam for the DISPATCHED tool, so the probe reads its own name there.
    assert data["inside"] == "e2e_invocation_probe", data
    assert data["outside"] is None, data


# -- a tool's own turn timeout ------------------------------------------------


@pytest.mark.needs("probe-tools")
async def test_a_call_is_cut_at_the_turn_timeout_its_tool_declares(seams_stack: TaiStack) -> None:
    api = seams_stack.api()
    # The deployment sets no turn timeout, so the same wait in a tool that declares none runs to its end.
    assert await run_result(api, "e2e_sleep", {"seconds": 3}) == "slept"
    assert await run_result(api, "e2e_sleep_own_timeout", {"seconds": 0.1}) == "slept"
    _status, error = await run_refused(api, "e2e_sleep_own_timeout", seconds=20)
    assert "turn exceeded the 2s turn timeout" in error


# -- the four call paths reach the one seam ----------------------------------


async def test_an_mcp_tools_call_is_one_row_under_the_mcp_door(seams_stack: TaiStack) -> None:
    async with seams_stack.mcp() as mcp:
        run = _data(await mcp.call_tool("e2e_run_probe"))["run"]
    assert run is not None
    row = await row_of(seams_stack.api(), run)
    assert (row["kind"], row["door"], row["outcome"]) == ("tool", "mcp", "success")


async def test_a_plain_run_tool_call_is_one_row_under_the_tools_door(seams_stack: TaiStack) -> None:
    api = seams_stack.api()
    run = (await run_result(api, "e2e_run_probe", {}))["run"]
    row = await row_of(api, run)
    assert (row["kind"], row["door"], row["outcome"]) == ("tool", "api:tools", "success")


async def test_a_client_tool_call_is_nested_in_its_caller_and_recorded_one_level_up(seams_stack: TaiStack) -> None:
    async with seams_stack.mcp() as mcp:
        nested = _data(await mcp.call_tool("e2e_client_tool_call", {"target": USAGE_PROBE, "arguments": USAGE}))
    # The handle's call reads the run of the dispatch around it: no row of its own, its usage on that row.
    row = await row_of(seams_stack.api(), nested["run"])
    assert_recorded(row, door="mcp", principal=DEPLOYMENT_PRINCIPAL, key=None)


@pytest.mark.needs("mutable", "setting:SUB_MCP_REDIS_URL")
async def test_a_sub_mcp_call_is_one_row_under_the_sub_mcp_door(
    seams_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = seams_stack.api()
    slug = uniq("runsmount").replace("_", "-")
    await api.post("/api/sub-mcp", json={"slug": slug, "tools": [USAGE_PROBE]})
    try:
        async with seams_stack.mcp(path=f"/app/{slug}") as mcp:
            run = _data(await mcp.call_tool(USAGE_PROBE, USAGE))["run"]
        row = await row_of(api, run)
        assert_recorded(row, door="sub-mcp", principal=DEPLOYMENT_PRINCIPAL, key=None)
    finally:
        await api.delete(f"/api/sub-mcp/{slug}")
