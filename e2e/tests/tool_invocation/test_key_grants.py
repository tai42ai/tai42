"""A key's narrower grants bound what it may run, at every door it dispatches through.

Over ``runs_scope_stack`` (access control on) every route resolves to the ``e2e-all`` scope, and a
route resolving to several scopes needs each of them. The case maps ``GET /api/tools`` to one scope
more: a person's key, minted with ``e2e-all`` alone, is then refused the projected ``list_tools``
operation at ``POST /api/run-tool``, MCP ``tools/call`` and the background submit, while the person
itself runs it; ``list_extensions``, inside the key's grants, runs for the key at all three doors.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.stack import TaiStack

from ._runs_scope_support import Key, provision_person, root_api

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:accounts",
    "kind:tool_runs",
    "setting:tai42_e2e_fixtures.seams",
    "setting:seeded-access-control",
)

_OUTSIDE = "list_tools"
_OUTSIDE_ROUTE = "/api/tools"
_INSIDE = "list_extensions"
_REFUSAL = "insufficient scope"


@asynccontextmanager
async def _route_narrowed(root: ApiClient, uniq: Callable[[str], str]) -> AsyncIterator[None]:
    """``GET /api/tools`` resolving to one scope more than ``e2e-all`` for the span of the block."""
    scope_id = uniq("narrow").replace("_", "-")
    await root.post("/api/auth/scopes", json={"scope_id": scope_id, "url": _OUTSIDE_ROUTE})
    try:
        yield
    finally:
        removed = await root.request_raw("DELETE", "/api/auth/scopes/urls", json={"url": _OUTSIDE_ROUTE})
        assert removed.status_code == 200, removed.text


async def _run_tool(api: ApiClient, tool: str) -> httpx.Response:
    return await api.request_raw("POST", "/api/run-tool", json={"tool_name": tool, "arguments": {}})


async def _submit(api: ApiClient, tool: str) -> httpx.Response:
    return await api.request_raw("POST", "/api/tool-runs", json={"tool_name": tool, "arguments": {}})


async def _over_mcp(stack: TaiStack, key: Key, tool: str) -> Any:
    async with stack.mcp(port=stack.port_a, auth=key.token) as mcp:
        return await mcp.call_tool(tool, {}, raise_on_error=False)


async def test_a_tool_outside_a_keys_grants_is_refused_at_every_door_and_one_inside_them_runs(
    runs_scope_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    person = await provision_person(runs_scope_stack, uniq, keys=1)
    (key,) = person.keys
    async with _route_narrowed(root_api(runs_scope_stack), uniq):

        async def refused() -> httpx.Response | None:
            answer = await _run_tool(key.api, _OUTSIDE)
            return answer if answer.status_code == 403 else None

        answer = await wait_for_async(refused, deadline=30.0, message="the narrowed route never refused the key")
        assert _REFUSAL in answer.text, answer.text
        submitted = await _submit(key.api, _OUTSIDE)
        assert submitted.status_code == 403, submitted.text
        assert _REFUSAL in submitted.text, submitted.text
        over_mcp = await _over_mcp(runs_scope_stack, key, _OUTSIDE)
        assert over_mcp.is_error, over_mcp
        assert _REFUSAL in str(over_mcp.content), over_mcp

        ran = await _run_tool(person.account, _OUTSIDE)
        assert ran.status_code == 200, ran.text

        inside = await _run_tool(key.api, _INSIDE)
        assert inside.status_code == 200, inside.text
        assert (await _submit(key.api, _INSIDE)).status_code == 202
        assert not (await _over_mcp(runs_scope_stack, key, _INSIDE)).is_error
