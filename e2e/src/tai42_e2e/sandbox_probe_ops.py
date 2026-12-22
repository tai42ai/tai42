"""The e2e sandbox probe's ops on a stack's compute: one op as the deployment's root or in an open MCP session, and
its reap driven until it reaps a session."""

from __future__ import annotations

from typing import Any

from tai42_e2e.mcp import McpClient
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async


async def sandbox_probe(stack: TaiStack, op: str, **arguments: Any) -> dict[str, Any]:
    """One op of the e2e sandbox probe, as the deployment's root."""
    async with stack.mcp(auth=stack.auth_token) as mcp:
        return await sandbox_probe_on(mcp, op, **arguments)


async def sandbox_probe_on(mcp: McpClient, op: str, **arguments: Any) -> dict[str, Any]:
    """One op of the e2e sandbox probe in an open session of ``mcp``, raising loudly on a tool error (the outcome dict
    on success)."""
    result = await mcp.call_tool("e2e_sandbox_probe", {"op": op, **arguments})
    return result.data


async def reap_until(mcp: McpClient, session_id: str) -> None:
    """Drive the sandbox probe's reap in a session of ``mcp`` until it reaps ``session_id``."""

    async def reaped() -> bool:
        return session_id in (await sandbox_probe_on(mcp, "reap"))["reaped"]

    await wait_for_async(reaped, deadline=10.0, message=f"the short-TTL session {session_id} was never reaped")


__all__ = [
    "reap_until",
    "sandbox_probe",
    "sandbox_probe_on",
]
