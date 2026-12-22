"""The process app's MCP surface emptied between tests: the server's tools and the preset manager's presets."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from tai42_skeleton.app import instance
from tai42_skeleton.tools.binding.surface import remove_surface_tool

if TYPE_CHECKING:
    from collections.abc import Iterator


async def remove_every_surface_tool() -> None:
    """Remove every tool from the process app's MCP server."""
    server = instance.app._fast_mcp
    for tool in list(await server.local_provider.list_tools()):
        remove_surface_tool(server, tool.name)


async def remove_every_preset() -> None:
    """Remove every preset the process app's preset manager holds, registered or quarantined."""
    manager = instance.app.preset_manager
    for name in list(manager.registered_names()):
        await manager.remove(name)
    for name in list(manager.quarantined_names()):
        manager.drop_quarantine(name)


@pytest.fixture
def clean_server() -> Iterator[None]:
    """Clear the process app's MCP server of its tools around a test.

    The server outlives one ``app_context``, so a tool a test binds would collide with the next
    test's bind under ``on_duplicate="error"``.
    """
    asyncio.run(remove_every_surface_tool())
    yield
    asyncio.run(remove_every_surface_tool())


@pytest.fixture
def presets_and_tools_removed_after() -> Iterator[None]:
    """After the test, remove every preset and every tool the process app holds.

    The preset manager and the server outlive one ``app_context``, so a preset or a base tool a
    test binds would collide with the next test's bind under ``on_duplicate="error"``.
    """
    yield
    asyncio.run(remove_every_preset())
    asyncio.run(remove_every_surface_tool())
