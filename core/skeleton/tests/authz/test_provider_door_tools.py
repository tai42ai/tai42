"""The marketplace's provider door as MCP tools: which of its operations the projection serves, and the
administrator fence in the request caller's tool decision over the marketplace router.

The look-up and the vendor app's reads are projected like the catalog reads, removing a vendor app like the
destructive operations (withheld when ``expose_destructive`` is off), and setting a vendor app's credentials is
authority-changing (off the default surface, projected only when included). Each projected door operation is
refused to a non-administrator before its body runs, as its route is.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.errors import PermissionDeniedError

from .test_caller_fence import _decide_as, _denied_as, ac  # noqa: F401  (ac: the policy-store fixture)

_DOOR = ("marketplace_discover", "get_vendor_app", "discover_vendor_app", "delete_vendor_app", "put_vendor_app")
_VENDOR_APP = {"item": "acme", "connector": "acme"}


def _manifest(**api_tools: Any) -> Manifest:
    return Manifest.model_validate(
        {
            "api_tools": {"enabled": True, **api_tools},
            "routers_modules": ["tai42_skeleton.routers.marketplace"],
            "default_routers": "none",
        }
    )


def _projected(manifest: Manifest) -> set[str]:
    async def run() -> set[str]:
        async with app.app_context(manifest):
            return set(await app.tools.get_tools())

    return asyncio.run(run()) & set(_DOOR)


def test_by_default_setting_a_vendor_app_stays_off_while_the_other_four_are_projected(ac) -> None:  # noqa: F811
    assert _projected(_manifest()) == {
        "marketplace_discover",
        "get_vendor_app",
        "discover_vendor_app",
        "delete_vendor_app",
    }


def test_with_destructive_tools_withheld_removing_a_vendor_app_is_not_projected(ac) -> None:  # noqa: F811
    assert _projected(_manifest(expose_destructive=False)) == {
        "marketplace_discover",
        "get_vendor_app",
        "discover_vendor_app",
    }


def test_setting_a_vendor_app_is_projected_only_when_included(ac) -> None:  # noqa: F811
    assert "put_vendor_app" in _projected(_manifest(include=["put_vendor_app"]))


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("marketplace_discover", {"address": "https://mcp.example.com/mcp"}),
        ("get_vendor_app", _VENDOR_APP),
        ("discover_vendor_app", _VENDOR_APP),
        ("delete_vendor_app", _VENDOR_APP),
        ("put_vendor_app", {**_VENDOR_APP, "client_id": "app"}),
    ],
)
def test_a_non_administrator_is_refused_each_door_tool_before_it_runs(ac, tool: str, arguments: dict) -> None:  # noqa: F811
    manifest = _manifest(include=["put_vendor_app"])

    async def run() -> PermissionDeniedError:
        async with app.app_context(manifest):
            denied = await _denied_as("editor-key", ("*",), tool, arguments)
            await _decide_as("root", ("*",), tool, arguments)
            return denied

    assert "is not permitted for 'editor-key'" in str(asyncio.run(run()))
