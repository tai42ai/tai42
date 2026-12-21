"""A preset's fixed values and advertised defaults, over a base that changes what it is handed."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, cast

import pytest
from fastmcp import FastMCP
from fastmcp.tools import Tool
from tai42_contract.app import TaiApp
from tai42_contract.presets import PresetInputSchemaSupport

from tai42_skeleton.presets.bind import preset_bind
from tai42_skeleton.tools.binding.in_process_run import in_process_body
from tai42_skeleton.tools.binding.preset_tool import PresetTool
from tai42_skeleton.tools.binding.transformed_run import transformed_tool_runner

from ._bind_app_fakes import OneToolTools

_CALLER_SCHEMA = {
    "type": "object",
    "properties": {"tags": {"type": "array"}},
    "additionalProperties": False,
}


class _PayloadSupport:
    def input_schema_support(self, base_tool: str) -> PresetInputSchemaSupport:
        return PresetInputSchemaSupport(payload_arg="payload")


class _App:
    def __init__(self, tool: Tool) -> None:
        self.tools = OneToolTools(tool)
        self.presets = _PayloadSupport()


def _changing_base() -> Tool:
    def changing(cfg: dict[str, Any], payload: dict[str, Any] | None = None) -> dict[str, int]:
        """Add to every list it is handed, and answer their lengths."""
        lists = [cfg["tags"], *([payload["tags"]] if payload and "tags" in payload else [])]
        for tags in lists:
            tags.append("added")
        return {"longest": max(len(tags) for tags in lists)}

    return Tool.from_function(changing, name="changing")


async def _in_process(tool: PresetTool) -> Any:
    return await in_process_body(tool.name, tool, FastMCP("in-process"))({})


async def _at_the_edge(tool: PresetTool) -> Any:
    return (await tool.run({})).structured_content


async def _by_a_branch(tool: PresetTool) -> Any:
    return await transformed_tool_runner(tool, lambda: FastMCP("in-process"))()


@pytest.mark.parametrize("call", [_in_process, _at_the_edge, _by_a_branch])
@pytest.mark.parametrize(
    ("fixed", "authored"),
    [
        ({"cfg": {"tags": []}}, {}),
        ({"cfg": {"tags": []}}, {"input_schema": _CALLER_SCHEMA}),
        ({"cfg": {"tags": []}, "payload": {"tags": []}}, {"input_schema": _CALLER_SCHEMA}),
        ({"cfg": {"tags": []}}, {"input_schema": _CALLER_SCHEMA, "input_map": "{}"}),
        (
            {"cfg": {"tags": []}},
            {"input_schema": _CALLER_SCHEMA, "input_map": "{payload: {tags: $fixed.cfg.tags}}"},
        ),
    ],
    ids=["hidden", "beside-a-payload", "in-the-payload", "under-an-input-map", "read-by-an-input-map"],
)
async def test_a_base_that_changes_a_fixed_value_gets_it_unchanged_at_the_next_call(
    fixed: dict[str, Any], authored: dict[str, Any], call: Callable[[PresetTool], Awaitable[Any]]
) -> None:
    app = cast("TaiApp", _App(_changing_base()))
    tool = await preset_bind(app, "changing", fixed, name="p", **authored)
    assert [await call(tool) for _ in range(3)] == [{"longest": 1}] * 3


async def test_a_base_that_changes_an_advertised_default_gets_it_unchanged_at_the_next_call() -> None:
    def changing(cfg: dict[str, Any] = {"tags": [1]}) -> dict[str, Any]:  # noqa: B006 the shared default is the case
        """Add to the list it is handed."""
        cfg["tags"].append(2)
        return cfg

    app = cast("TaiApp", _App(Tool.from_function(changing, name="changing")))
    tool = await preset_bind(app, "changing", {}, name="p")
    assert [await _in_process(tool) for _ in range(2)] == [{"tags": [1, 2]}] * 2
    assert tool.parameters["properties"]["cfg"]["default"] == {"tags": [1]}
