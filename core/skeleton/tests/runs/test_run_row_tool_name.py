"""A tool dispatch's runs-index row names the tool it dispatched, read back through ``GET /api/runs``."""

from __future__ import annotations

import asyncio

import pytest

import tai42_skeleton.operations.runs as runs_operations
from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.runs import chokepoint

from .._http_requests import http_request
from .._http_responses import response_data
from .conftest import FakeRunIndexPg

pytestmark = pytest.mark.usefixtures("door_context", "as_the_platform")


def test_a_plain_tool_runs_row_names_its_tool(pg: FakeRunIndexPg, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chokepoint, "component_store_configured", lambda _component: True)
    monkeypatch.setattr(runs_operations, "component_store_configured", lambda _component: True)
    monkeypatch.setattr(runs_operations, "acts_as_every_owner", lambda: True)
    manifest = Manifest.model_validate(
        {"tools": [{"title": "fxt", "module": "tests.app._fixtures.plain_tools", "include": ["greet"]}]}
    )

    async def run() -> list[dict]:
        async with app.app_context(manifest):
            from tai42_skeleton.routers import runs as runs_router

            assert await app.tools.run_tool("greet", {"name": "ann"}) == "hello ann"
            response = await runs_router.list_runs(http_request("GET", "/api/runs"))
        return response_data(response)["items"]

    (row,) = asyncio.run(run())
    assert (row["kind"], row["preset"], row["tool"]) == ("tool", None, "greet")
