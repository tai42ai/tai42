"""A change of a sub-MCP mount, and a refused config change, as a client holding a session on the mount sees it.

The assembled app runs under uvicorn on a loopback port with the access-control gate on, and the
pinned SDK's own clients hold the sessions, on a streamable-HTTP and on an SSE mount. A change of
the mount never cuts a call that runs on it, the call that makes the change among them: the call
answers, then its app closes and a new session is served what the registration names now.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest
from tai42_kit.time_testing import wait_reached
from tests.app import _reload_drive_state

from tai42_skeleton.app.instance import app
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.sub_mcp import service
from tai42_skeleton.sub_mcp import store as store_mod
from tai42_skeleton.sub_mcp.store import InMemorySubMcpStore

from ._served_app import (
    ADMIN_KEY,
    IGNORE_UNCLOSED_SSE_READER,
    REQUEST_TIMEOUT_S,
    bearer,
    mcp_session,
    served,
    served_process,
)

pytestmark = [
    pytest.mark.usefixtures(served_process.__name__),
    IGNORE_UNCLOSED_SSE_READER,
]

SLUG = "utilities"
MANIFEST = {
    "default_routers": "none",
    "tools": [
        {"title": "drive", "module": "tests.app._fixtures.reload_drive", "include": ["held_call"]},
        {
            "title": "mounts",
            "module": "tests.app._fixtures.mount_changes",
            "include": ["remove_mount", "replace_mount"],
        },
    ],
}


@asynccontextmanager
async def _mounted(monkeypatch: pytest.MonkeyPatch, transport: str, tools: list[str]) -> AsyncIterator[str]:
    """Serve the app with ``tools`` registered under ``SLUG``; yield the URL a session opens at."""
    monkeypatch.setattr(store_mod, "_IN_MEMORY_STORE", InMemorySubMcpStore())
    async with served(monkeypatch, MANIFEST) as server:
        await service.register_sub_mcp_app(SLUG, tools, transport=transport)
        yield f"{server.base_url}/app/{SLUG}{'/sse' if transport == 'sse' else ''}"


async def _listed(url: str) -> list[str]:
    async with mcp_session(url) as session:
        return [tool.name for tool in (await session.list_tools()).tools]


async def _mount_status(url: str) -> int:
    """The status a GET of ``url`` answers, read without the body: a served SSE stream does not end by itself."""
    headers = {"Accept": "text/event-stream", **bearer(ADMIN_KEY)}
    async with (
        httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S) as client,
        client.stream("GET", url, headers=headers) as response,
    ):
        return response.status_code


@pytest.mark.parametrize("transport", ["http", "sse"])
async def test_an_edit_lets_the_running_call_answer(monkeypatch: pytest.MonkeyPatch, transport: str) -> None:
    state = _reload_drive_state.reset()
    async with _mounted(monkeypatch, transport, ["held_call"]) as url, mcp_session(url) as session:
        call = asyncio.create_task(session.call_tool("held_call", {}))
        await wait_reached(state.held_started, "the call running on the mount")
        await service.register_sub_mcp_app(SLUG, ["remove_mount"], transport=transport)
        assert await _listed(url) == ["remove_mount"]
        state.release_held.set()
        result = await call
        assert not result.isError, result
        assert result.structuredContent == {"result": "released"}


@pytest.mark.parametrize("transport", ["http", "sse"])
async def test_a_mount_is_removed_through_itself(monkeypatch: pytest.MonkeyPatch, transport: str) -> None:
    async with _mounted(monkeypatch, transport, ["remove_mount"]) as url:
        async with mcp_session(url) as session:
            result = await session.call_tool("remove_mount", {"slug": SLUG})
            assert result.structuredContent == {"result": True}
        assert await _mount_status(url) == 404


@pytest.mark.parametrize("transport", ["http", "sse"])
async def test_a_mount_is_edited_through_itself(monkeypatch: pytest.MonkeyPatch, transport: str) -> None:
    async with _mounted(monkeypatch, transport, ["replace_mount"]) as url:
        async with mcp_session(url) as session:
            result = await session.call_tool(
                "replace_mount", {"slug": SLUG, "tools": ["held_call"], "transport": transport}
            )
            assert result.structuredContent == {"result": "replaced"}
        assert await _listed(url) == ["held_call"]


@pytest.mark.parametrize("transport", ["http", "sse"])
async def test_a_refused_config_change_leaves_the_mounts_session_open(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    async with _mounted(monkeypatch, transport, ["held_call"]) as url, mcp_session(url) as session:
        refused = {**MANIFEST, "storage_module": "no_such_module_xyz"}
        monkeypatch.setattr(app.config.config_manager, "read_manifest", lambda: refused)
        with pytest.raises(Exception, match="no_such_module_xyz"):
            await reload_gate.run(app.admin.reload_config, reimports=True)
        assert [tool.name for tool in (await session.list_tools()).tools] == ["held_call"]
