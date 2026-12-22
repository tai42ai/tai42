"""What a preset over a mounted server's tool answers in process: what the tool answers, over one remote call."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tai42_skeleton.app.instance import app

from .._fakes.mcp_surface import clean_server
from .._fakes.remote_mcp_tool import WireClient, served, tool_result

pytestmark = pytest.mark.usefixtures(
    "process_app_bound",
    clean_server.__name__,
    "preset_use_admitted",
    "preset_manager_restored",
    "door_context",
    "as_the_platform",
)

_PRESET = "mounted_answers"


@pytest.mark.parametrize(
    "answer",
    [tool_result('{"k": "a\\ud83d"}'), tool_result('{"done": true}'), tool_result("boom", is_error=True)],
    ids=["surrogate", "value", "error"],
)
def test_a_preset_over_a_mounted_tool_answers_as_the_tool_does_over_one_remote_call(answer: Any) -> None:
    client = WireClient(answer)

    async def outcome(tool: str) -> tuple[str, Any, int]:
        before = len(client.sent)
        try:
            kind, answered = "answered", await app.tools.run_tool(tool, {})
        except Exception as exc:
            kind, answered = type(exc).__name__, str(exc).replace(repr(tool), "the tool")
        return kind, answered, len(client.sent) - before

    async def run() -> None:
        async with served({"type": "object", "properties": {}}, client) as base:
            await app.preset_manager.register(_PRESET, base, {}, [], "d")
            direct, preset = await outcome(base), await outcome(_PRESET)
        assert preset == direct
        assert direct[2] == 1

    asyncio.run(run())
