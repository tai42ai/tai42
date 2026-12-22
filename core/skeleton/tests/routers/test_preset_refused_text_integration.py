"""A preset save the database refuses for its text, on real Postgres: every list still answers without it.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastmcp import Client
from tai42_kit.clients import client_ctx
from tai42_kit.db import apply_migrations
from tai42_kit.settings import reset_all_settings
from tests._store_sql import execute_store_sql

import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.app import instance
from tai42_skeleton.db import skeleton_entry
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.routers import presets as router

from .._env_gated_tiers import require_real_pg
from .._fakes.mcp_surface import remove_every_preset, remove_every_surface_tool
from .._http_requests import json_request
from .._http_responses import response_data, response_error
from .._refused_text import each_refused_text

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("emit", "door_context", "as_the_platform", "access_control_off"),
]

_MANIFEST = {
    "extensions_modules": ["tests.presets._ext_fixtures"],
    "tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["weather"]}],
}


def _schema(title: str) -> dict[str, Any]:
    return {"type": "object", "properties": {"city": {"type": "string", "title": title}}}


async def _create(name: str, title: str) -> Any:
    body = {"name": name, "base_tool": "weather", "description": "d", "output_schema": _schema(title)}
    return await router.create_preset(json_request("POST", "/api/presets", body=body))


@pytest.fixture
async def kept(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """The name of a preset saved through the door, in a running app over the real store."""
    require_real_pg("a json column's check")
    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    reset_all_settings()
    await apply_migrations([skeleton_entry()])
    name = f"kept_{uuid.uuid4().hex[:12]}"
    async with instance.app.app_context(Manifest.model_validate(_MANIFEST)):
        try:
            created = await _create(name, "City")
            assert created.status_code == 200, response_error(created)
            yield name
        finally:
            await remove_every_preset()
            await remove_every_surface_tool()
            await execute_store_sql(
                "DELETE FROM versioned_documents WHERE kind = 'preset' AND name LIKE %s", (f"{name}%",)
            )


async def _listed(name: str) -> tuple[dict[str, Any], dict[str, str]]:
    """The presets the route lists and the tools an MCP client lists, as JSON text, whose names start with ``name``."""
    rows = response_data(await router.list_presets(json_request("GET", "/api/presets")))
    async with Client(instance.app._fast_mcp) as client:
        tools = await client.list_tools()
    return (
        {row["name"]: row for row in rows if row["name"].startswith(name)},
        {tool.name: tool.model_dump_json() for tool in tools if tool.name.startswith(name)},
    )


@each_refused_text
async def test_a_refused_create_leaves_every_list_as_it_was(kept: str, text: str, refusal: type[Exception]) -> None:
    before = await _listed(kept)
    assert [list(listing) for listing in before] == [[kept], [kept]]
    with pytest.raises(refusal):
        await _create(f"{kept}_refused", text)
    assert await _listed(kept) == before


@each_refused_text
async def test_a_refused_version_leaves_every_list_as_it_was(kept: str, text: str, refusal: type[Exception]) -> None:
    before = await _listed(kept)
    with pytest.raises(refusal):
        await router.save_version(
            json_request("POST", f"/api/presets/{kept}/versions", name=kept, body={"output_schema": _schema(text)})
        )
    assert await _listed(kept) == before
