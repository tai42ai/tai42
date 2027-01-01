"""Which of a set of names a tool is registered under: each name once, whoever may use the tool."""

from __future__ import annotations

from tai42_skeleton.app import instance
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.registered import registered_tools

_MANIFEST = {"tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["echo", "weather"]}]}


async def test_the_names_a_tool_is_registered_under_are_answered_once_each() -> None:
    async with instance.app.app_context(Manifest.model_validate(_MANIFEST)):
        assert await registered_tools(instance.app, iter(["echo", "no-such-tool", "weather", "echo"])) == {
            "echo",
            "weather",
        }
        assert await registered_tools(instance.app, []) == set()
