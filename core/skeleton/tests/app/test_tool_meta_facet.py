"""The in-process tool-metadata patch facet door (``app.tool_meta.patch``).

Driven over the true :class:`PostgresToolMetaStore` on the stateful fake Postgres (the
``pg`` fixture) — so the in-process door runs the SAME operation as the HTTP PATCH door
(identical validation and record shape), proven by comparing the two doors' outputs and
by the shared unknown-folder refusal.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

import pytest

from tai42_skeleton.app import instance
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError
from tai42_skeleton.routers import tool_meta as router

from .._fakes.mcp_surface import clean_server
from .._http_requests import json_request
from .._http_responses import response_data
from ..tool_meta.conftest import FakeToolMetaPg, serve_fake_tool_meta_pg, weather_and_echo_bound

__all__ = ["clean_server", "weather_and_echo_bound"]

pytestmark = pytest.mark.usefixtures("access_control_off", weather_and_echo_bound.__name__)


@pytest.fixture(autouse=True)
def _tool_meta_store_configured(monkeypatch):
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "x")


@pytest.fixture
def pg(monkeypatch: pytest.MonkeyPatch) -> FakeToolMetaPg:
    return serve_fake_tool_meta_pg(monkeypatch)


def _run(coro_factory: Callable[[], Coroutine[Any, Any, None]]) -> None:
    asyncio.run(coro_factory())


async def _create_folder(name: str) -> str:
    resp = await router.create_folder(json_request("POST", "/api/tool-meta/folders", body={"name": name}))
    return response_data(resp)["id"]


def test_patch_sets_tags_and_folder(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        folder_id = await _create_folder("bucket")
        row = await instance.app.tool_meta.patch("weather", tags=["a", "b"], folder_id=folder_id)
        assert row["tags"] == ["a", "b"]
        assert row["folder_id"] == folder_id

    _run(run)


def test_patch_tags_none_leaves_tags_untouched(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        await instance.app.tool_meta.patch("weather", tags=["keep"])
        folder_id = await _create_folder("bucket")
        # A folder-only patch leaves the tag set intact.
        row = await instance.app.tool_meta.patch("weather", folder_id=folder_id)
        assert row["tags"] == ["keep"]
        assert row["folder_id"] == folder_id

    _run(run)


def test_patch_tags_replace_the_whole_set(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        await instance.app.tool_meta.patch("weather", tags=["a", "b"])
        row = await instance.app.tool_meta.patch("weather", tags=["c"])
        assert row["tags"] == ["c"]

    _run(run)


def test_patch_unknown_folder_raises_like_http_door(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        with pytest.raises(BadRequestError) as exc_info:
            await instance.app.tool_meta.patch("weather", folder_id="nope")
        assert "does not exist" in exc_info.value.message

    _run(run)


def test_patch_of_a_name_no_tool_holds_is_not_found(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        with pytest.raises(NotFoundError, match=r"^unknown tool: absent$"):
            await instance.app.tool_meta.patch("absent", tags=["a"])
        assert pg.meta == {}

    _run(run)


def test_patch_response_shape_equals_http_door(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        facet_row = await instance.app.tool_meta.patch("weather", tags=["a"])
        http_row = response_data(
            await router.upsert_tool_meta(
                json_request("PATCH", "/api/tool-meta/tools/echo", body={"tags": ["a"]}, tool_name="echo")
            )
        )
        assert set(facet_row) == set(http_row)

    _run(run)
