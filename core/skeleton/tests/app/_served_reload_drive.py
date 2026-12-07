"""The reload-drive scenario served for real: its manifest and the session doors that reach its tools,
a config reload from no request, and the live generation's in-flight count once its answered requests end."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from tai42_kit.time_testing import condition_holds_within_bound

from tai42_skeleton.app.epoch import current_epoch
from tai42_skeleton.app.instance import app
from tai42_skeleton.app.reload_gate import reload_gate

from ._served_app import served

RELOAD_DRIVE_MODULE = "tests.app._fixtures.reload_drive"
RELOAD_DRIVE_MANIFEST = {
    "default_routers": "none",
    "tools": [{"title": "drive", "module": RELOAD_DRIVE_MODULE, "include": ["drive_reload", "held_call"]}],
}
RELOAD_DRIVE_TOOLS = ["drive_reload", "held_call"]
DRAIN_BUDGET_S = 2.0


@pytest.fixture
def drain_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tool-runs shutdown drain budget set to ``DRAIN_BUDGET_S``."""
    monkeypatch.setenv("TAI_TOOL_RUNS_SHUTDOWN_DRAIN_SECONDS", str(DRAIN_BUDGET_S))


@asynccontextmanager
async def reload_drive_door_url(monkeypatch: pytest.MonkeyPatch, door: str) -> AsyncIterator[str]:
    """Serve the manifest and yield the URL a client opens a session at on ``door``."""
    transport, _, where = door.partition("-")
    main_transport = "sse" if (transport, where) == ("sse", "main") else "http"
    async with served(monkeypatch, RELOAD_DRIVE_MANIFEST, transport=main_transport) as server:
        if where == "main":
            yield f"{server.base_url}/sse" if transport == "sse" else f"{server.base_url}/mcp"
            return
        slug = f"app-{transport}"
        await app.sub_app.mcp_sub_app_router.register_sub_mcp_app(
            slug, RELOAD_DRIVE_TOOLS, transport="sse" if transport == "sse" else "http"
        )
        yield f"{server.base_url}/app/{slug}/sse" if transport == "sse" else f"{server.base_url}/app/{slug}"


async def reload_from_outside_any_session() -> None:
    """Run the real config reload through the gate from no request (a separate door)."""
    await reload_gate.run(lambda: app.admin.reload_config(), reimports=False)


async def in_flight_settled_at(count: int) -> int:
    """The live generation's in-flight count once it settled at ``count``, or as it stands at ``WAIT_TIMEOUT_S``.

    A client reads a reply before the server's request handler has returned, so a count read
    at once can still include the request just answered.
    """
    epoch = current_epoch()
    await condition_holds_within_bound(lambda: epoch.in_flight == count)
    return epoch.in_flight
