"""A preset leaves an argument its caller omits to whoever declared its default, so it answers as its tool does."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

import pytest
from fastmcp import Client
from pydantic import Field

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.binding.preset_tool import PresetTool
from tai42_skeleton.tools.binding.transformed_run import transformed_tool_runner
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

from .._fakes.mcp_surface import clean_server
from .conftest import client_tool_handle

pytestmark = pytest.mark.usefixtures(
    "process_app_bound",
    clean_server.__name__,
    "preset_use_admitted",
    "preset_manager_restored",
    "door_context",
    "as_the_platform",
)


async def below_its_bound(x: Annotated[int, Field(ge=1)] = 0) -> list[Any]:
    """Answer what it is given."""
    return [x]


async def null_for_a_text(x: str = None) -> list[Any]:  # noqa: RUF013 - a null its own hint refuses is the case  # pyright: ignore[reportArgumentType] - the default is meant to break the hint
    """Answer what it is given."""
    return [x]


async def over_its_length(x: Annotated[str, Field(max_length=2)] = "abc") -> list[Any]:
    """Answer what it is given."""
    return [x]


async def _run_tool(name: str) -> Any:
    return await app.tools.run_tool(name, {})


async def _handle(name: str) -> Any:
    return await (await client_tool_handle(name)).invoke({})


async def _edge(name: str) -> Any:
    async with Client(app._fast_mcp) as client:
        return (await client.call_tool(name, {})).data


@pytest.mark.parametrize("door", [_run_tool, _handle, _edge])
@pytest.mark.parametrize(("tool", "default"), [(below_its_bound, 0), (null_for_a_text, None), (over_its_length, "abc")])
def test_a_default_its_own_constraint_refuses_is_the_functions_to_apply_through_a_preset_too(
    tool: Callable[..., Awaitable[Any]], default: Any, door: Callable[[str], Awaitable[Any]]
) -> None:
    async def run() -> list[Any]:
        async with app.app_context(Manifest.model_validate({"extensions_modules": ["tests.presets._ext_fixtures"]})):
            app.tools.tool(force=True)(tool)
            await app.preset_manager.register("omitting", tool.__name__, {}, [["exta"]], "d")
            return [await door(name) for name in (tool.__name__, "omitting", "omitting_exta")]

    assert asyncio.run(run()) == [[default]] * 3


@pytest.mark.parametrize(("tool", "default"), [(below_its_bound, 0), (null_for_a_text, None), (over_its_length, "abc")])
def test_a_value_an_extension_gives_a_preset_is_validated_though_it_equals_the_default(
    tool: Callable[..., Awaitable[Any]], default: Any
) -> None:
    async def run() -> list[str]:
        async with app.app_context(Manifest.model_validate({})):
            app.tools.tool(force=True)(tool)
            await app.preset_manager.register("omitting", tool.__name__, {}, [], "d")
            preset = await app._fast_mcp.get_tool("omitting")
            assert isinstance(preset, PresetTool)
            wrapped = transformed_tool_runner(preset, lambda: app._fast_mcp)
            assert await wrapped() == [default]
            with pytest.raises(ToolArgumentsRefusedError) as direct:
                await app.tools.run_tool(tool.__name__, {"x": default})
            with pytest.raises(ToolArgumentsRefusedError) as given:
                await wrapped(x=default)
            return [str(direct.value).replace(tool.__name__, "tool"), str(given.value).replace("omitting", "tool")]

    direct, given = asyncio.run(run())
    assert given == direct


def test_a_branch_over_a_preset_advertises_its_functions_defaults() -> None:
    async def run() -> list[Any]:
        async with app.app_context(Manifest.model_validate({"extensions_modules": ["tests.presets._ext_fixtures"]})):
            app.tools.tool(force=True)(over_its_length)
            await app.preset_manager.register("omitting", over_its_length.__name__, {}, [["exta"]], "d")
            async with Client(app._fast_mcp) as client:
                served = {tool.name: tool.inputSchema for tool in await client.list_tools()}
            return [served[name]["properties"]["x"] for name in (over_its_length.__name__, "omitting", "omitting_exta")]

    direct, preset, branch = asyncio.run(run())
    assert direct["default"] == "abc"
    assert direct == preset == branch
